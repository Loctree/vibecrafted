//! Read-only projection and bounded collector for optional Tokscale telemetry.
//!
//! Mirrors the trust and safety contract of
//! `vibecrafted_core/runtime/telemetry/tokscale.py`:
//! * `usage_report()` only reads `<home>/telemetry/tokscale/models.json` and
//!   never spawns `tokscale` or creates files.
//! * `collect()` runs inside `collect_local_usage()` with a strict timeout and
//!   never invokes interactive, network-mutating, or submission subcommands.
//! * A recent reading suppresses recollection across restarts only for the
//!   same source and collector. Legacy and imported files remain readable.
//! * Reported zero costs stay `pricing: "known"` with `cost: Some(0.0)`;
//!   missing, malformed, or unpriced-flagged costs stay `pricing: "unknown"`
//!   with `cost: None`. Rates are never fabricated.

use std::collections::{BTreeMap, HashMap};
use std::env;
use std::ffi::OsStr;
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{LazyLock, Mutex, PoisonError};
use std::time::{Duration, Instant, SystemTime};

use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};

use crate::fs_fingerprint::{FileStamp, TRUST_AFTER, digest_matching_tree};
use crate::usage::{UsageFilter, provider_pool, regular_file};

pub const TOKSCALE_SCHEMA: &str = "vibecrafted.tokscale-usage.v1";
pub const TOKSCALE_CACHE_RELATIVE: &str = "telemetry/tokscale/models.json";

const DEFAULT_TIMEOUT: Duration = Duration::from_secs(15);
const DEFAULT_REFRESH_COOLDOWN: Duration = Duration::from_secs(1800);
const MIN_TIMEOUT_SECS: f64 = 0.05;
const MAX_TIMEOUT_SECS: f64 = 120.0;
const MAX_OUTPUT_BYTES: usize = 16 * 1024 * 1024;
const MAX_CACHE_BYTES: u64 = 16 * 1024 * 1024;
const SOURCE_CLI: &str = "tokscale.cli";
const SOURCE_CACHE: &str = "cache:tokscale";
const SOURCE_IMPORT: &str = "import:tokscale-json";

const FORBIDDEN_TOKENS: &[&str] = &[
    "login",
    "logout",
    "submit",
    "autosubmit",
    "config",
    "qr",
    "delete-submitted-data",
    "wrapped",
    "headless",
    "--full",
    "--workspace",
    "--test-data",
    "--write-cache",
    "--set",
    "--api-key",
];

const UNPRICED_MARKERS: &[&str] = &[
    "unpriced",
    "stale pricing",
    "cost totals may be incomplete",
    "model not found",
];

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct TokscaleTelemetry {
    pub available: bool,
    pub schema: String,
    pub status: String,
    pub reason: String,
    pub source: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub refreshed_at: Option<String>,
    pub totals: TokscaleTotals,
    #[serde(default)]
    pub providers: Vec<TokscaleProviderSummary>,
    #[serde(default)]
    pub models: Vec<TokscaleModelRow>,
    #[serde(default)]
    pub diagnostics: Vec<String>,
}

impl Default for TokscaleTelemetry {
    fn default() -> Self {
        Self {
            available: false,
            schema: TOKSCALE_SCHEMA.to_string(),
            status: "absent".to_string(),
            reason: "cache_absent".to_string(),
            source: SOURCE_CACHE.to_string(),
            refreshed_at: None,
            totals: TokscaleTotals::default(),
            providers: Vec::new(),
            models: Vec::new(),
            diagnostics: Vec::new(),
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct TokscaleTotals {
    pub input: u64,
    pub output: u64,
    pub cache_read: u64,
    pub cache_write: u64,
    pub messages: u64,
    pub tokens_total: u64,
    pub cost: Option<f64>,
    pub pricing: String,
    #[serde(default)]
    pub group_by: String,
}

impl Default for TokscaleTotals {
    fn default() -> Self {
        Self {
            input: 0,
            output: 0,
            cache_read: 0,
            cache_write: 0,
            messages: 0,
            tokens_total: 0,
            cost: None,
            pricing: "unknown".to_string(),
            group_by: String::new(),
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct TokscaleProviderSummary {
    pub provider: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub agent: Option<String>,
    pub input: u64,
    pub output: u64,
    pub cache_read: u64,
    pub cache_write: u64,
    pub tokens_total: u64,
    pub messages: u64,
    pub model_count: usize,
    pub cost: Option<f64>,
    pub pricing: String,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
pub struct TokscaleModelRow {
    pub client: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub agent: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub provider: Option<String>,
    pub model: String,
    pub input: u64,
    pub output: u64,
    pub cache_read: u64,
    pub cache_write: u64,
    pub reasoning: u64,
    pub messages: u64,
    pub tokens_total: u64,
    pub pricing: String,
    pub cost: Option<f64>,
    pub familiar_client: bool,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct CachedReading {
    schema: String,
    status: String,
    reason: String,
    generated_at: String,
    source: String,
    provenance: CachedProvenance,
    freshness: CachedFreshness,
    models: Vec<CachedModel>,
    totals: CachedTotals,
    usage: Vec<Value>,
    diagnostics: Vec<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct CachedProvenance {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    collection_identity: Option<TokscaleCollectionIdentity>,
    binary: Option<String>,
    home: Option<String>,
    commands: Vec<Vec<String>>,
    offline_models: bool,
    usage_opt_in: bool,
    refresh: bool,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct CachedFreshness {
    collected_at: String,
    age_seconds: u64,
    stale: bool,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct CachedModel {
    client: String,
    agent: Option<String>,
    provider: Option<String>,
    model: String,
    input: u64,
    output: u64,
    cache_read: u64,
    cache_write: u64,
    reasoning: u64,
    messages: u64,
    pricing: String,
    cost: Option<f64>,
    familiar_client: bool,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct CachedTotals {
    input: u64,
    output: u64,
    cache_read: u64,
    cache_write: u64,
    messages: u64,
    cost: Option<f64>,
    pricing: String,
    group_by: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct TokscaleCollectOutcome {
    pub status: String,
    pub reason: String,
}

#[must_use]
pub fn cache_path(home: &Path) -> PathBuf {
    home.join("telemetry").join("tokscale").join("models.json")
}

/// Read-only projection of `<home>/telemetry/tokscale/models.json`.
/// Never spawns `tokscale` and never writes to disk.
#[must_use]
pub fn read_report(home: &Path, filter: &UsageFilter) -> TokscaleTelemetry {
    let path = cache_path(home);
    if !regular_file(&path) {
        return match fs::symlink_metadata(&path) {
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => TokscaleTelemetry::default(),
            _ => TokscaleTelemetry {
                status: "error".to_string(),
                reason: "cache_unreadable".to_string(),
                diagnostics: vec!["cache_unreadable".to_string()],
                ..TokscaleTelemetry::default()
            },
        };
    }
    let Ok(meta) = fs::symlink_metadata(&path) else {
        return TokscaleTelemetry {
            status: "error".to_string(),
            reason: "cache_unreadable".to_string(),
            diagnostics: vec!["cache_unreadable".to_string()],
            ..TokscaleTelemetry::default()
        };
    };
    if meta.len() > MAX_CACHE_BYTES {
        return TokscaleTelemetry {
            status: "error".to_string(),
            reason: "cache_too_large".to_string(),
            diagnostics: vec!["cache_too_large".to_string()],
            ..TokscaleTelemetry::default()
        };
    }
    let Ok(bytes) = fs::read(&path) else {
        return TokscaleTelemetry {
            status: "error".to_string(),
            reason: "cache_unreadable".to_string(),
            diagnostics: vec!["cache_unreadable".to_string()],
            ..TokscaleTelemetry::default()
        };
    };
    let Ok(raw) = serde_json::from_slice::<Value>(&bytes) else {
        return TokscaleTelemetry {
            status: "error".to_string(),
            reason: "cache_malformed".to_string(),
            diagnostics: vec!["cache_malformed".to_string()],
            ..TokscaleTelemetry::default()
        };
    };
    let fallback_stamp = meta
        .modified()
        .ok()
        .map(|stamp| DateTime::<Utc>::from(stamp).to_rfc3339());
    let Some(parsed) = parse_reading(&raw, fallback_stamp.as_deref()) else {
        return TokscaleTelemetry {
            status: "error".to_string(),
            reason: "cache_unrecognized".to_string(),
            diagnostics: vec!["cache_unrecognized".to_string()],
            ..TokscaleTelemetry::default()
        };
    };
    apply_filter(parsed, filter)
}

const TIMEOUT_RETRY_COOLDOWN: Duration = Duration::from_secs(1800);

const PROVIDER_HOME_KEYS: &[&str] = &[
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "GROK_HOME",
    "KIMI_DATA_DIR",
    "COPILOT_HOME",
    "GEMINI_CLI_HOME",
    "ANTIGRAVITY_DATA_DIR",
    "PI_CODING_AGENT_DIR",
];

/// A configuration check before the expensive session store walk. Persist
/// digests so the cache can retain its redacted home and command fields.
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
struct TokscaleCollectionIdentity {
    source: String,
    collector: String,
}

struct TokscaleSource {
    home: PathBuf,
    inherit_home: bool,
    fingerprint: String,
}

impl TokscaleSource {
    fn resolve(env_map: &BTreeMap<String, String>) -> Option<Self> {
        let home = resolve_source_home(env_map)?;
        let inherit_home = env_map
            .get("HOME")
            .and_then(|p| fs::canonicalize(p).ok())
            .is_some_and(|p| p == home);
        // An isolated --home replaces these values before launching Tokscale.
        // Only inherited paths can change the effective source.
        let inherited: &[&str] = if inherit_home {
            &[
                "TOKSCALE_HOME",
                "XDG_DATA_HOME",
                "XDG_CONFIG_HOME",
                "XDG_CACHE_HOME",
            ]
        } else {
            &[]
        };
        let mut digest = Sha256::new();
        digest.update(b"tokscale.source.v1\0");
        digest.update([u8::from(inherit_home)]);
        digest.update(home.as_os_str().as_encoded_bytes());
        for &name in PROVIDER_HOME_KEYS.iter().chain(inherited) {
            if let Some(value) = env_map.get(name).filter(|v| !v.is_empty()) {
                // A provider can supply a list. A literal directory (including
                // one with a comma in its name) takes precedence. Fingerprint
                // resolved paths so aliases and trailing slashes are harmless.
                let mut add = |entry: &str| {
                    let path = expand_tilde(entry, home.to_str());
                    let resolved = fs::canonicalize(&path)
                        .or_else(|_| std::path::absolute(&path))
                        .unwrap_or(path);
                    digest.update([0]);
                    digest.update(name);
                    digest.update([0]);
                    digest.update(resolved.as_os_str().as_encoded_bytes());
                };
                if PROVIDER_HOME_KEYS.contains(&name)
                    && value.contains(',')
                    && !expand_tilde(value, home.to_str()).is_dir()
                {
                    for entry in value.split(',').map(str::trim).filter(|s| !s.is_empty()) {
                        add(entry);
                    }
                } else {
                    add(value);
                }
            }
        }
        Some(Self {
            home,
            inherit_home,
            fingerprint: format!("{:x}", digest.finalize()),
        })
    }

    fn apply_child_env(&self, command: &mut Command) {
        if !self.inherit_home {
            command
                .env("HOME", &self.home)
                .env("XDG_CONFIG_HOME", self.home.join(".config"))
                .env("XDG_CACHE_HOME", self.home.join(".cache"))
                .env("XDG_DATA_HOME", self.home.join(".local").join("share"))
                .env("TOKSCALE_HOME", &self.home);
        }
    }
}

impl TokscaleCollectionIdentity {
    fn new(source: String, binary: &Path, stamp: FileStamp, timeout: Duration) -> Self {
        let mut digest = Sha256::new();
        digest.update(b"tokscale.collector.v1\0");
        digest.update(binary.as_os_str().as_encoded_bytes());
        stamp.feed_digest(&mut digest);
        digest.update(timeout.as_nanos().to_le_bytes());
        Self {
            source,
            collector: format!("{:x}", digest.finalize()),
        }
    }
}

#[derive(Clone, PartialEq, Eq)]
struct TokscaleCacheKey {
    identity: TokscaleCollectionIdentity,
    store_digest: [u8; 32],
    dest_stamp: Option<FileStamp>,
}

#[derive(Clone)]
struct CachedTokscaleCollect {
    key: TokscaleCacheKey,
    outcome: TokscaleCollectOutcome,
    timed_out: bool,
    recorded_at: Instant,
}

static TOKSCALE_COLLECT_CACHE: LazyLock<Mutex<HashMap<PathBuf, CachedTokscaleCollect>>> =
    LazyLock::new(Mutex::default);

#[cfg(test)]
std::thread_local! {
    static TOKSCALE_DIGEST_COUNT: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
    static TOKSCALE_SPAWN_COUNT: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

#[cfg(test)]
fn record_tokscale_spawn() {
    TOKSCALE_SPAWN_COUNT.with(|count| count.set(count.get() + 1));
}

/// Bounded one-shot collection of `tokscale models --json` into
/// `<home>/telemetry/tokscale/models.json`.
pub(crate) fn collect(home: &Path) -> TokscaleCollectOutcome {
    collect_with_lookup(home, env::vars_os())
}

fn collect_with_lookup<I, K, V>(home: &Path, vars: I) -> TokscaleCollectOutcome
where
    I: IntoIterator<Item = (K, V)>,
    K: AsRef<OsStr>,
    V: AsRef<OsStr>,
{
    collect_with_lookup_trust(home, vars, TRUST_AFTER)
}

fn resolve_refresh_cooldown(env_map: &BTreeMap<String, String>, trust_after: Duration) -> Duration {
    if let Some(value) = env_map
        .get("VIBECRAFTED_TOKSCALE_REFRESH_INTERVAL_S")
        .map(|value| value.trim())
        .filter(|value| !value.is_empty())
    {
        return value
            .parse::<u64>()
            .map(Duration::from_secs)
            .unwrap_or(DEFAULT_REFRESH_COOLDOWN);
    }
    if trust_after.is_zero() {
        Duration::ZERO
    } else {
        DEFAULT_REFRESH_COOLDOWN
    }
}

fn collect_with_lookup_trust<I, K, V>(
    home: &Path,
    vars: I,
    trust_after: Duration,
) -> TokscaleCollectOutcome
where
    I: IntoIterator<Item = (K, V)>,
    K: AsRef<OsStr>,
    V: AsRef<OsStr>,
{
    let env_map = vars
        .into_iter()
        .filter_map(|(k, v)| {
            Some((
                k.as_ref().to_str()?.to_string(),
                v.as_ref().to_str()?.to_string(),
            ))
        })
        .collect::<BTreeMap<String, String>>();

    if is_truthy(
        env_map
            .get("VIBECRAFTED_TOKSCALE_DISABLE")
            .map(String::as_str),
    ) {
        return TokscaleCollectOutcome {
            status: "unavailable".to_string(),
            reason: "disabled".to_string(),
        };
    }

    let now = Utc::now().format("%Y-%m-%dT%H:%M:%SZ").to_string();
    let dest = cache_path(home);

    if let Some(import_raw) = env_map
        .get("VIBECRAFTED_TOKSCALE_JSON")
        .map(|s| s.trim())
        .filter(|s| !s.is_empty())
    {
        return import_from_path(Path::new(import_raw), &dest, &now);
    }

    let source = TokscaleSource::resolve(&env_map);
    // Keep fail-open refreshes for the same store, including binary upgrades,
    // but never present a known different store as the fallback for this one.
    let existing = read_existing_good(&dest).filter(|reading| {
        match (&source, &reading.provenance.collection_identity) {
            (Some(current), Some(previous)) => current.fingerprint == previous.source,
            _ => true,
        }
    });

    let Some(binary) = resolve_binary(&env_map) else {
        if let Some(mut kept) = existing {
            let tag = "refresh_cli_absent_kept_cache";
            if kept.diagnostics.last().map(String::as_str) != Some(tag) {
                kept.diagnostics.push(tag.to_string());
                let _ = write_cached_reading(&dest, &kept);
            }
            return TokscaleCollectOutcome {
                status: kept.status,
                reason: kept.reason,
            };
        }
        if !cache_already_has_status(&dest, "absent", "cli_absent") {
            let absent =
                empty_cached_reading("absent", "cli_absent", &now, SOURCE_CLI, None, vec![]);
            let _ = write_cached_reading(&dest, &absent);
        }
        return TokscaleCollectOutcome {
            status: "absent".to_string(),
            reason: "cli_absent".to_string(),
        };
    };

    let Some(source) = source else {
        if let Some(mut kept) = existing {
            let tag = "refresh_home_unresolvable_kept_cache";
            if kept.diagnostics.last().map(String::as_str) != Some(tag) {
                kept.diagnostics.push(tag.to_string());
                let _ = write_cached_reading(&dest, &kept);
            }
            return TokscaleCollectOutcome {
                status: kept.status,
                reason: kept.reason,
            };
        }
        if !cache_already_has_status(&dest, "unavailable", "home_unresolvable") {
            let reading = empty_cached_reading(
                "unavailable",
                "home_unresolvable",
                &now,
                SOURCE_CLI,
                Some(&binary),
                vec!["home_unresolvable".to_string()],
            );
            let _ = write_cached_reading(&dest, &reading);
        }
        return TokscaleCollectOutcome {
            status: "unavailable".to_string(),
            reason: "home_unresolvable".to_string(),
        };
    };

    let timeout = resolve_timeout(&env_map);
    let now_sys = SystemTime::now();
    let binary_stamp = FileStamp::for_path(&binary);
    let dest_stamp = FileStamp::for_path(&dest);
    let identity = binary_stamp.map(|stamp| {
        TokscaleCollectionIdentity::new(source.fingerprint.clone(), &binary, stamp, timeout)
    });
    let refresh_cooldown = resolve_refresh_cooldown(&env_map, trust_after);
    if !refresh_cooldown.is_zero() {
        let cache = TOKSCALE_COLLECT_CACHE
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        if let Some(cached) = cache.get(&dest) {
            if !cached.timed_out
                && matches!(cached.outcome.status.as_str(), "observed" | "partial")
                && cached.recorded_at.elapsed() < refresh_cooldown
                && identity.as_ref() == Some(&cached.key.identity)
                && cached.key.dest_stamp == dest_stamp
            {
                return cached.outcome.clone();
            }
        } else if let (Some(kept), Some(current)) = (&existing, &identity)
            && kept.source == SOURCE_CLI
            && kept.provenance.collection_identity.as_ref() == Some(current)
            && matches!(kept.status.as_str(), "observed" | "partial")
            && dest_stamp
                .and_then(|stamp| now_sys.duration_since(stamp.modified).ok())
                .is_some_and(|age| age < refresh_cooldown)
        {
            return TokscaleCollectOutcome {
                status: kept.status.clone(),
                reason: kept.reason.clone(),
            };
        }
    }
    let binary_trusted = binary_stamp
        .as_ref()
        .is_some_and(|stamp| stamp.is_trusted(now_sys, trust_after));
    let dest_trusted = dest_stamp
        .as_ref()
        .is_some_and(|stamp| stamp.is_trusted(now_sys, trust_after));
    if binary_trusted && dest_trusted {
        let cache = TOKSCALE_COLLECT_CACHE
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        if let Some(cached) = cache.get(&dest)
            && cached.timed_out
            && cached.recorded_at.elapsed() < TIMEOUT_RETRY_COOLDOWN
            && identity.as_ref() == Some(&cached.key.identity)
            && cached.key.dest_stamp == dest_stamp
        {
            return cached.outcome.clone();
        }
    }
    let (store_digest, store_trusted) = tokscale_store_digest(&source.home, &env_map, trust_after);
    let cache_key = identity.clone().map(|identity| TokscaleCacheKey {
        identity,
        store_digest,
        dest_stamp,
    });
    if store_trusted
        && binary_trusted
        && dest_trusted
        && let Some(key) = &cache_key
    {
        let cache = TOKSCALE_COLLECT_CACHE
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        if let Some(cached) = cache.get(&dest)
            && !cached.timed_out
            && cached.key == *key
        {
            return cached.outcome.clone();
        }
    }

    let source_home_text = source.home.to_string_lossy();
    let args = [
        "--offline",
        "--home",
        source_home_text.as_ref(),
        "--no-spinner",
        "models",
        "--json",
    ];
    if let Some(bad) = forbidden_token(&args) {
        return TokscaleCollectOutcome {
            status: "error".to_string(),
            reason: format!("refused_forbidden_token:{bad}"),
        };
    }

    let mut command = Command::new(&binary);
    command
        .args(["--offline", "--home"])
        .arg(&source.home)
        .args(["--no-spinner", "models", "--json"])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    source.apply_child_env(&mut command);

    #[cfg(test)]
    record_tokscale_spawn();
    let (code, stdout, stderr, timed_out) = run_bounded(command, timeout);
    let unpriced = has_unpriced_marker(&stderr);
    let payload = extract_json(&stdout);

    if timed_out && payload.is_none() {
        let outcome = handle_refresh_failure(
            &dest,
            existing,
            "timeout",
            "models_timeout",
            &now,
            &binary,
            vec!["models_timeout".to_string()],
        );
        record_tokscale_cache(&dest, cache_key, &outcome, true);
        return outcome;
    }
    if code != 0 && payload.is_none() {
        let outcome = handle_refresh_failure(
            &dest,
            existing,
            "error",
            "models_failed",
            &now,
            &binary,
            vec![format!("models_exit:{code}")],
        );
        record_tokscale_cache(&dest, cache_key, &outcome, false);
        return outcome;
    }
    let Some(payload) = payload else {
        let outcome = handle_refresh_failure(
            &dest,
            existing,
            "error",
            "models_malformed_json",
            &now,
            &binary,
            vec!["models_malformed_json".to_string()],
        );
        record_tokscale_cache(&dest, cache_key, &outcome, false);
        return outcome;
    };

    let Some((models, totals, mut diagnostics)) = parse_models_payload(&payload, unpriced) else {
        let outcome = handle_refresh_failure(
            &dest,
            existing,
            "error",
            "models_unrecognized",
            &now,
            &binary,
            vec!["models_unrecognized".to_string()],
        );
        record_tokscale_cache(&dest, cache_key, &outcome, timed_out);
        return outcome;
    };

    let (status, reason) = if timed_out {
        diagnostics.push("models_timeout_partial".to_string());
        ("partial", "models_timeout_partial")
    } else if unpriced {
        diagnostics.push("unpriced_or_stale_pricing".to_string());
        ("partial", "unpriced_or_stale_pricing")
    } else {
        ("observed", "models_ok")
    };

    let bin_name = binary
        .file_name()
        .and_then(OsStr::to_str)
        .unwrap_or("tokscale")
        .to_string();
    let reading = CachedReading {
        schema: TOKSCALE_SCHEMA.to_string(),
        status: status.to_string(),
        reason: reason.to_string(),
        generated_at: now.clone(),
        source: SOURCE_CLI.to_string(),
        provenance: CachedProvenance {
            collection_identity: identity,
            binary: Some(bin_name.clone()),
            home: Some("<source-home>".to_string()),
            commands: vec![vec![
                bin_name,
                "--offline".to_string(),
                "--home".to_string(),
                "<source-home>".to_string(),
                "--no-spinner".to_string(),
                "models".to_string(),
                "--json".to_string(),
            ]],
            offline_models: true,
            usage_opt_in: false,
            refresh: true,
        },
        freshness: CachedFreshness {
            collected_at: now,
            age_seconds: 0,
            stale: false,
        },
        models,
        totals,
        usage: Vec::new(),
        diagnostics,
    };
    let written = write_cached_reading(&dest, &reading);
    let outcome = TokscaleCollectOutcome {
        status: reading.status,
        reason: reading.reason,
    };
    if written {
        record_tokscale_cache(&dest, cache_key, &outcome, timed_out);
    }
    outcome
}

fn record_tokscale_cache(
    dest: &Path,
    cache_key: Option<TokscaleCacheKey>,
    outcome: &TokscaleCollectOutcome,
    timed_out: bool,
) {
    let Some(mut key) = cache_key else {
        return;
    };
    key.dest_stamp = FileStamp::for_path(dest);
    TOKSCALE_COLLECT_CACHE
        .lock()
        .unwrap_or_else(PoisonError::into_inner)
        .insert(
            dest.to_path_buf(),
            CachedTokscaleCollect {
                key,
                outcome: outcome.clone(),
                timed_out,
                recorded_at: Instant::now(),
            },
        );
}

fn cache_already_has_status(path: &Path, status: &str, reason: &str) -> bool {
    if !regular_file(path) {
        return false;
    }
    let Ok(bytes) = fs::read(path) else {
        return false;
    };
    let Ok(raw) = serde_json::from_slice::<Value>(&bytes) else {
        return false;
    };
    raw.get("schema").and_then(Value::as_str) == Some(TOKSCALE_SCHEMA)
        && raw.get("status").and_then(Value::as_str) == Some(status)
        && raw.get("reason").and_then(Value::as_str) == Some(reason)
}

fn tokscale_store_digest(
    source_home: &Path,
    env_map: &BTreeMap<String, String>,
    trust_after: Duration,
) -> ([u8; 32], bool) {
    #[cfg(test)]
    TOKSCALE_DIGEST_COUNT.with(|count| count.set(count.get() + 1));
    let mut roots = vec![
        source_home.join(".claude/projects"),
        source_home.join(".config/claude/projects"),
        source_home.join(".codex/sessions"),
        source_home.join(".codex/archived_sessions"),
        source_home.join(".grok/sessions"),
        source_home.join(".kimi/sessions"),
        source_home.join(".kimi-code/sessions"),
        source_home.join(".copilot"),
        source_home.join(".gemini/tmp"),
        source_home.join(".gemini/antigravity/conversations"),
        source_home.join(".gemini/antigravity-cli/conversations"),
        source_home.join(".gemini/antigravity-ide/conversations"),
        source_home.join(".gemini/antigravity-backup/conversations"),
        source_home.join(".gemini/antigravity-acp/conversations"),
        source_home.join(".config/antigravity/conversations"),
        source_home.join(".config/opencode"),
        source_home.join(".local/share/opencode"),
        source_home.join(".omp/agent/sessions"),
    ];
    for &var in PROVIDER_HOME_KEYS {
        if let Some(raw) = env_map.get(var).map(|s| s.trim()).filter(|s| !s.is_empty()) {
            for part in raw.split(',').map(str::trim).filter(|s| !s.is_empty()) {
                let root = expand_tilde(part, env_map.get("HOME").map(String::as_str));
                if var == "GEMINI_CLI_HOME" {
                    roots.push(if root.file_name().is_some_and(|n| n == ".gemini") {
                        root.join("tmp")
                    } else {
                        root.join(".gemini/tmp")
                    });
                } else if var == "ANTIGRAVITY_DATA_DIR"
                    && (root.join("conversations").is_dir()
                        || root.ends_with(".gemini/antigravity-cli"))
                {
                    roots.push(root.join("conversations"));
                } else {
                    roots.push(root);
                }
            }
        }
    }
    roots.sort();
    roots.dedup();
    digest_matching_tree(
        &roots,
        &[],
        &|path| {
            matches!(
                path.extension().and_then(|e| e.to_str()),
                Some("jsonl" | "json" | "zst" | "db" | "pb")
            ) || path
                .file_name()
                .and_then(|n| n.to_str())
                .is_some_and(|n| n.ends_with(".db-wal") || n.ends_with(".db-shm"))
        },
        trust_after,
    )
}

fn import_from_path(import_path: &Path, dest: &Path, now: &str) -> TokscaleCollectOutcome {
    let Ok(bytes) = fs::read(import_path) else {
        let reading = empty_cached_reading(
            "error",
            "import_missing",
            now,
            SOURCE_IMPORT,
            None,
            vec!["import_missing".to_string()],
        );
        let _ = write_cached_reading(dest, &reading);
        return TokscaleCollectOutcome {
            status: "error".to_string(),
            reason: "import_missing".to_string(),
        };
    };
    let Ok(raw) = serde_json::from_slice::<Value>(&bytes) else {
        let reading = empty_cached_reading(
            "error",
            "import_malformed_json",
            now,
            SOURCE_IMPORT,
            None,
            vec!["import_malformed_json".to_string()],
        );
        let _ = write_cached_reading(dest, &reading);
        return TokscaleCollectOutcome {
            status: "error".to_string(),
            reason: "import_malformed_json".to_string(),
        };
    };
    let Some(mut reading) = parse_to_cached(&raw, now, SOURCE_IMPORT) else {
        let reading = empty_cached_reading(
            "error",
            "import_unrecognized",
            now,
            SOURCE_IMPORT,
            None,
            vec!["import_unrecognized".to_string()],
        );
        let _ = write_cached_reading(dest, &reading);
        return TokscaleCollectOutcome {
            status: "error".to_string(),
            reason: "import_unrecognized".to_string(),
        };
    };
    reading.source = SOURCE_IMPORT.to_string();
    let _ = write_cached_reading(dest, &reading);
    TokscaleCollectOutcome {
        status: reading.status,
        reason: reading.reason,
    }
}

fn handle_refresh_failure(
    dest: &Path,
    existing: Option<CachedReading>,
    status: &str,
    reason: &str,
    now: &str,
    binary: &Path,
    diagnostics: Vec<String>,
) -> TokscaleCollectOutcome {
    if let Some(mut kept) = existing {
        let tag = format!("refresh_failed_kept_cache:{reason}");
        if kept.diagnostics.last().map(String::as_str) != Some(tag.as_str()) {
            kept.diagnostics.push(tag);
            let _ = write_cached_reading(dest, &kept);
        }
        return TokscaleCollectOutcome {
            status: kept.status,
            reason: kept.reason,
        };
    }
    let reading = empty_cached_reading(status, reason, now, SOURCE_CLI, Some(binary), diagnostics);
    let _ = write_cached_reading(dest, &reading);
    TokscaleCollectOutcome {
        status: reading.status,
        reason: reading.reason,
    }
}

fn read_existing_good(path: &Path) -> Option<CachedReading> {
    if !regular_file(path) {
        return None;
    }
    let meta = fs::symlink_metadata(path).ok()?;
    if meta.len() > MAX_CACHE_BYTES {
        return None;
    }
    let bytes = fs::read(path).ok()?;
    let raw = serde_json::from_slice::<Value>(&bytes).ok()?;
    let cached = parse_to_cached(&raw, &Utc::now().to_rfc3339(), SOURCE_CACHE)?;
    if cached.models.is_empty() {
        return None;
    }
    Some(cached)
}

fn empty_cached_reading(
    status: &str,
    reason: &str,
    now: &str,
    source: &str,
    binary: Option<&Path>,
    diagnostics: Vec<String>,
) -> CachedReading {
    CachedReading {
        schema: TOKSCALE_SCHEMA.to_string(),
        status: status.to_string(),
        reason: reason.to_string(),
        generated_at: now.to_string(),
        source: source.to_string(),
        provenance: CachedProvenance {
            collection_identity: None,
            binary: binary
                .and_then(Path::file_name)
                .and_then(OsStr::to_str)
                .map(str::to_string),
            home: None,
            commands: Vec::new(),
            offline_models: true,
            usage_opt_in: false,
            refresh: false,
        },
        freshness: CachedFreshness {
            collected_at: now.to_string(),
            age_seconds: 0,
            stale: false,
        },
        models: Vec::new(),
        totals: CachedTotals {
            input: 0,
            output: 0,
            cache_read: 0,
            cache_write: 0,
            messages: 0,
            cost: None,
            pricing: "unknown".to_string(),
            group_by: String::new(),
        },
        usage: Vec::new(),
        diagnostics,
    }
}

fn write_cached_reading(path: &Path, reading: &CachedReading) -> bool {
    let Some(parent) = path.parent() else {
        return false;
    };
    let Ok(bytes) = serde_json::to_vec_pretty(reading) else {
        return false;
    };
    if fs::create_dir_all(parent).is_err() {
        return false;
    }
    let tmp = parent.join(format!(
        "models.json.tmp.{}.{}",
        std::process::id(),
        Utc::now().timestamp_nanos_opt().unwrap_or_default()
    ));
    if fs::write(&tmp, bytes).is_err() {
        let _ = fs::remove_file(&tmp);
        return false;
    }
    if fs::rename(&tmp, path).is_err() {
        let _ = fs::remove_file(&tmp);
        return false;
    }
    true
}

fn run_bounded(mut command: Command, timeout: Duration) -> (i32, String, String, bool) {
    #[cfg(unix)]
    std::os::unix::process::CommandExt::process_group(&mut command, 0);
    let Ok(mut child) = command.spawn() else {
        return (127, String::new(), "spawn_failed".to_string(), false);
    };
    let stdout_pipe = child.stdout.take();
    let stderr_pipe = child.stderr.take();
    let stdout_reader = std::thread::spawn(move || read_capped(stdout_pipe, MAX_OUTPUT_BYTES));
    let stderr_reader = std::thread::spawn(move || read_capped(stderr_pipe, 256 * 1024));

    let deadline = Instant::now() + timeout;
    let mut timed_out = false;
    let exit_code = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status.code().unwrap_or(1),
            Ok(None) if Instant::now() >= deadline => {
                timed_out = true;
                kill_child_tree(&mut child);
                break 124;
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(20)),
            Err(_) => {
                kill_child_tree(&mut child);
                break 1;
            }
        }
    };

    let stdout = stdout_reader.join().unwrap_or_default();
    let stderr = stderr_reader.join().unwrap_or_default();
    (exit_code, stdout, stderr, timed_out)
}

fn kill_child_tree(child: &mut std::process::Child) {
    #[cfg(unix)]
    if let Ok(pgid) = libc::pid_t::try_from(child.id())
        && pgid > 1
    {
        // SAFETY: process_group(0) made this child the sole leader of a new group (`pgid > 1`).
        // The child has not been reaped, so its PID cannot have been reused.
        // nosemgrep: rust.lang.security.unsafe-usage.unsafe-usage -- kill(-pgid, SIGKILL) on dedicated process_group(0) before wait()
        unsafe {
            let _ = libc::kill(-pgid, libc::SIGKILL);
        }
    }
    let _ = child.kill();
    let _ = child.wait();
}

fn read_capped<R: Read>(pipe: Option<R>, limit: usize) -> String {
    let Some(pipe) = pipe else {
        return String::new();
    };
    let mut buf = Vec::new();
    let _ = pipe.take(limit as u64).read_to_end(&mut buf);
    String::from_utf8_lossy(&buf).into_owned()
}

fn resolve_timeout(env_map: &BTreeMap<String, String>) -> Duration {
    env_map
        .get("VIBECRAFTED_TOKSCALE_TIMEOUT_S")
        .and_then(|raw| raw.trim().parse::<f64>().ok())
        .filter(|secs| secs.is_finite() && *secs > 0.0)
        .map(|secs| Duration::from_secs_f64(secs.clamp(MIN_TIMEOUT_SECS, MAX_TIMEOUT_SECS)))
        .unwrap_or(DEFAULT_TIMEOUT)
}

fn resolve_source_home(env_map: &BTreeMap<String, String>) -> Option<PathBuf> {
    let raw = env_map
        .get("VIBECRAFTED_TOKSCALE_HOME")
        .map(|s| s.trim())
        .filter(|s| !s.is_empty())
        .or_else(|| {
            env_map
                .get("HOME")
                .map(|s| s.trim())
                .filter(|s| !s.is_empty())
        })?;
    let path = expand_tilde(raw, env_map.get("HOME").map(String::as_str));
    Some(fs::canonicalize(&path).unwrap_or(path))
}

fn expand_tilde(raw: &str, home: Option<&str>) -> PathBuf {
    if let Some(stripped) = raw.strip_prefix("~/")
        && let Some(home) = home.filter(|h| !h.is_empty())
    {
        return PathBuf::from(home).join(stripped);
    }
    PathBuf::from(raw)
}

fn resolve_binary(env_map: &BTreeMap<String, String>) -> Option<PathBuf> {
    if let Some(raw) = env_map
        .get("VIBECRAFTED_TOKSCALE_BIN")
        .map(|s| s.trim())
        .filter(|s| !s.is_empty())
    {
        let candidate = expand_tilde(raw, env_map.get("HOME").map(String::as_str));
        if is_executable(&candidate) {
            return Some(candidate);
        }
        if !raw.contains(std::path::MAIN_SEPARATOR)
            && !raw.contains('/')
            && let Some(found) = find_on_path(raw, env_map.get("PATH").map(String::as_str))
        {
            return Some(found);
        }
        return None;
    }
    find_on_path("tokscale", env_map.get("PATH").map(String::as_str))
}

fn find_on_path(name: &str, path_var: Option<&str>) -> Option<PathBuf> {
    let path_var = path_var?;
    for dir in env::split_paths(path_var) {
        let candidate = dir.join(name);
        if is_executable(&candidate) {
            return Some(candidate);
        }
    }
    None
}

fn is_executable(path: &Path) -> bool {
    let Ok(meta) = fs::metadata(path) else {
        return false;
    };
    if !meta.is_file() {
        return false;
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        meta.permissions().mode() & 0o111 != 0
    }
    #[cfg(not(unix))]
    {
        true
    }
}

fn forbidden_token<'a>(args: &[&'a str]) -> Option<&'a str> {
    args.iter().copied().find(|token| {
        let key = token.split('=').next().unwrap_or(token);
        FORBIDDEN_TOKENS.contains(&key)
    })
}

fn has_unpriced_marker(stderr: &str) -> bool {
    let lowered = stderr.to_ascii_lowercase();
    UNPRICED_MARKERS
        .iter()
        .any(|marker| lowered.contains(marker))
}

fn is_truthy(value: Option<&str>) -> bool {
    matches!(
        value.map(|s| s.trim().to_ascii_lowercase()).as_deref(),
        Some("1" | "true" | "yes" | "on")
    )
}

fn extract_json(stdout: &str) -> Option<Value> {
    let trimmed = stdout.trim();
    if trimmed.is_empty() {
        return None;
    }
    if let Ok(value) = serde_json::from_str::<Value>(trimmed) {
        return Some(value);
    }
    for (opener, closer) in [('{', '}'), ('[', ']')] {
        if let (Some(start), Some(end)) = (trimmed.find(opener), trimmed.rfind(closer))
            && end > start
            && let Ok(value) = serde_json::from_str::<Value>(&trimmed[start..=end])
        {
            return Some(value);
        }
    }
    None
}

fn parse_to_cached(raw: &Value, now: &str, default_source: &str) -> Option<CachedReading> {
    let obj = raw.as_object()?;
    if obj.get("schema").and_then(Value::as_str) == Some(TOKSCALE_SCHEMA) {
        let telemetry = parse_wrapped_reading(obj, Some(now))?;
        return Some(CachedReading {
            schema: TOKSCALE_SCHEMA.to_string(),
            status: telemetry.status,
            reason: telemetry.reason,
            generated_at: telemetry.refreshed_at.unwrap_or_else(|| now.to_string()),
            source: telemetry.source,
            provenance: CachedProvenance {
                collection_identity: if default_source == SOURCE_CACHE {
                    raw.pointer("/provenance/collection_identity")
                        .and_then(|value| serde_json::from_value(value.clone()).ok())
                } else {
                    None
                },
                binary: None,
                home: None,
                commands: Vec::new(),
                offline_models: true,
                usage_opt_in: false,
                refresh: false,
            },
            freshness: CachedFreshness {
                collected_at: now.to_string(),
                age_seconds: 0,
                stale: false,
            },
            models: telemetry
                .models
                .into_iter()
                .map(|m| CachedModel {
                    client: m.client,
                    agent: m.agent,
                    provider: m.provider,
                    model: m.model,
                    input: m.input,
                    output: m.output,
                    cache_read: m.cache_read,
                    cache_write: m.cache_write,
                    reasoning: m.reasoning,
                    messages: m.messages,
                    pricing: m.pricing,
                    cost: m.cost,
                    familiar_client: m.familiar_client,
                })
                .collect(),
            totals: CachedTotals {
                input: telemetry.totals.input,
                output: telemetry.totals.output,
                cache_read: telemetry.totals.cache_read,
                cache_write: telemetry.totals.cache_write,
                messages: telemetry.totals.messages,
                cost: telemetry.totals.cost,
                pricing: telemetry.totals.pricing,
                group_by: telemetry.totals.group_by,
            },
            usage: Vec::new(),
            diagnostics: telemetry.diagnostics,
        });
    }
    let (models, totals, diagnostics) = parse_models_payload(raw, false)?;
    let (status, reason) = if diagnostics.is_empty() {
        ("observed", "imported_models_json")
    } else {
        ("partial", "partial_parse")
    };
    Some(CachedReading {
        schema: TOKSCALE_SCHEMA.to_string(),
        status: status.to_string(),
        reason: reason.to_string(),
        generated_at: text_field(obj, "generated_at").unwrap_or_else(|| now.to_string()),
        source: default_source.to_string(),
        provenance: CachedProvenance {
            collection_identity: None,
            binary: None,
            home: None,
            commands: Vec::new(),
            offline_models: true,
            usage_opt_in: false,
            refresh: false,
        },
        freshness: CachedFreshness {
            collected_at: now.to_string(),
            age_seconds: 0,
            stale: false,
        },
        models,
        totals,
        usage: Vec::new(),
        diagnostics,
    })
}

fn parse_models_payload(
    payload: &Value,
    unpriced: bool,
) -> Option<(Vec<CachedModel>, CachedTotals, Vec<String>)> {
    let obj = payload.as_object()?;
    let entries = obj.get("entries")?.as_array()?;
    let mut diagnostics = Vec::new();
    let mut models = Vec::new();

    for (index, item) in entries.iter().enumerate() {
        let Some(raw) = item.as_object() else {
            diagnostics.push(format!("models_entry_skipped:{index}"));
            continue;
        };
        let client = text_field(raw, "client")
            .unwrap_or_default()
            .to_ascii_lowercase();
        let model = text_field(raw, "model").unwrap_or_default();
        if model.is_empty() {
            diagnostics.push(format!("models_entry_missing_model:{index}"));
            continue;
        }
        let agent = client_to_agent(&client).map(str::to_string);
        let (pricing, cost, cost_bad) = parse_cost(raw.get("cost"), unpriced);
        if cost_bad {
            diagnostics.push(format!("malformed_optional:cost:{model}"));
        }
        let (input, input_bad) = parse_u64(raw.get("input"));
        let (output, output_bad) = parse_u64(raw.get("output"));
        let (cache_read, cache_read_bad) =
            parse_u64(raw.get("cacheRead").or_else(|| raw.get("cache_read")));
        let (cache_write, cache_write_bad) =
            parse_u64(raw.get("cacheWrite").or_else(|| raw.get("cache_write")));
        let (reasoning, reasoning_bad) = parse_u64(raw.get("reasoning"));
        let (messages, messages_bad) =
            parse_u64(raw.get("messageCount").or_else(|| raw.get("messages")));
        for (bad, field) in [
            (input_bad, "input"),
            (output_bad, "output"),
            (cache_read_bad, "cache_read"),
            (cache_write_bad, "cache_write"),
            (reasoning_bad, "reasoning"),
            (messages_bad, "messages"),
        ] {
            if bad {
                diagnostics.push(format!("malformed_optional:{field}:{model}"));
            }
        }
        if agent.is_none() {
            let label = if client.is_empty() {
                "unknown"
            } else {
                client.as_str()
            };
            diagnostics.push(format!("unfamiliar_client:{label}"));
        }
        models.push(CachedModel {
            familiar_client: agent.is_some(),
            client: if client.is_empty() {
                "unknown".to_string()
            } else {
                client
            },
            agent,
            provider: text_field(raw, "provider").map(|s| s.to_ascii_lowercase()),
            model,
            input,
            output,
            cache_read,
            cache_write,
            reasoning,
            messages,
            pricing,
            cost,
        });
    }

    let (totals_pricing, totals_cost, totals_cost_bad) = parse_cost(obj.get("totalCost"), unpriced);
    if totals_cost_bad {
        diagnostics.push("malformed_optional:totalCost".to_string());
    }
    let totals = CachedTotals {
        input: parse_u64(obj.get("totalInput")).0,
        output: parse_u64(obj.get("totalOutput")).0,
        cache_read: parse_u64(obj.get("totalCacheRead")).0,
        cache_write: parse_u64(obj.get("totalCacheWrite")).0,
        messages: parse_u64(obj.get("totalMessages")).0,
        cost: totals_cost,
        pricing: totals_pricing,
        group_by: text_field(obj, "groupBy").unwrap_or_default(),
    };

    Some((models, totals, diagnostics))
}

fn parse_reading(raw: &Value, fallback_stamp: Option<&str>) -> Option<TokscaleTelemetry> {
    let obj = raw.as_object()?;
    if obj.get("schema").and_then(Value::as_str) == Some(TOKSCALE_SCHEMA) {
        return parse_wrapped_reading(obj, fallback_stamp);
    }
    if obj.get("entries").and_then(Value::as_array).is_some()
        || obj.contains_key("totalInput")
        || obj.contains_key("groupBy")
    {
        let (models, totals, diagnostics) = parse_models_payload(raw, false)?;
        let model_rows: Vec<TokscaleModelRow> = models.into_iter().map(row_from_cached).collect();
        let providers = aggregate_providers(&model_rows);
        let tokens_total = totals
            .input
            .saturating_add(totals.output)
            .saturating_add(totals.cache_read)
            .saturating_add(totals.cache_write);
        let status = if diagnostics.is_empty() {
            "observed"
        } else {
            "partial"
        };
        let reason = if diagnostics.is_empty() {
            "imported_models_json"
        } else {
            "partial_parse"
        };
        return Some(TokscaleTelemetry {
            available: true,
            schema: TOKSCALE_SCHEMA.to_string(),
            status: status.to_string(),
            reason: reason.to_string(),
            source: SOURCE_CACHE.to_string(),
            refreshed_at: text_field(obj, "generated_at")
                .or_else(|| fallback_stamp.map(str::to_string)),
            totals: TokscaleTotals {
                input: totals.input,
                output: totals.output,
                cache_read: totals.cache_read,
                cache_write: totals.cache_write,
                messages: totals.messages,
                tokens_total,
                cost: totals.cost,
                pricing: totals.pricing,
                group_by: totals.group_by,
            },
            providers,
            models: model_rows,
            diagnostics,
        });
    }
    None
}

fn parse_wrapped_reading(
    obj: &serde_json::Map<String, Value>,
    fallback_stamp: Option<&str>,
) -> Option<TokscaleTelemetry> {
    let status = text_field(obj, "status")
        .map(|s| s.to_ascii_lowercase())
        .unwrap_or_else(|| "observed".to_string());
    let reason = text_field(obj, "reason").unwrap_or_else(|| status.clone());
    let source = text_field(obj, "source").unwrap_or_else(|| SOURCE_CACHE.to_string());
    let refreshed_at = obj
        .get("freshness")
        .and_then(Value::as_object)
        .and_then(|fresh| text_field(fresh, "collected_at"))
        .or_else(|| text_field(obj, "generated_at"))
        .or_else(|| fallback_stamp.map(str::to_string));

    let mut diagnostics = obj
        .get("diagnostics")
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(Value::as_str)
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();

    let mut models = Vec::new();
    if let Some(items) = obj.get("models").and_then(Value::as_array) {
        for (index, item) in items.iter().enumerate() {
            let Some(raw) = item.as_object() else {
                diagnostics.push(format!("models_entry_skipped:{index}"));
                continue;
            };
            let client = text_field(raw, "client")
                .unwrap_or_default()
                .to_ascii_lowercase();
            let model = text_field(raw, "model").unwrap_or_default();
            if model.is_empty() {
                diagnostics.push(format!("models_entry_missing_model:{index}"));
                continue;
            }
            let agent = text_field(raw, "agent")
                .map(|s| s.to_ascii_lowercase())
                .or_else(|| client_to_agent(&client).map(str::to_string));
            let explicit_pricing = text_field(raw, "pricing")
                .map(|s| s.to_ascii_lowercase())
                .unwrap_or_else(|| "unknown".to_string());
            let (pricing, cost) = if explicit_pricing == "known" {
                let (p, c, bad) = parse_cost(raw.get("cost"), false);
                if bad {
                    diagnostics.push(format!("malformed_optional:cost:{model}"));
                }
                (p, c)
            } else {
                ("unknown".to_string(), None)
            };
            let input = parse_u64(raw.get("input")).0;
            let output = parse_u64(raw.get("output")).0;
            let cache_read = parse_u64(raw.get("cache_read").or_else(|| raw.get("cacheRead"))).0;
            let cache_write = parse_u64(raw.get("cache_write").or_else(|| raw.get("cacheWrite"))).0;
            let reasoning = parse_u64(raw.get("reasoning")).0;
            let messages = parse_u64(raw.get("messages").or_else(|| raw.get("messageCount"))).0;
            let tokens_total = input
                .saturating_add(output)
                .saturating_add(cache_read)
                .saturating_add(cache_write);
            let familiar_client = agent
                .as_deref()
                .is_some_and(|a| client_to_agent(a).is_some() || a == "agy");
            models.push(TokscaleModelRow {
                client: if client.is_empty() {
                    "unknown".to_string()
                } else {
                    client
                },
                agent,
                provider: text_field(raw, "provider").map(|s| s.to_ascii_lowercase()),
                model,
                input,
                output,
                cache_read,
                cache_write,
                reasoning,
                messages,
                tokens_total,
                pricing,
                cost,
                familiar_client,
            });
        }
    }

    let totals_raw = obj.get("totals").and_then(Value::as_object);
    let totals = if let Some(t) = totals_raw {
        let explicit_pricing = text_field(t, "pricing")
            .map(|s| s.to_ascii_lowercase())
            .unwrap_or_else(|| "unknown".to_string());
        let (pricing, cost) = if explicit_pricing == "known" {
            let (p, c, bad) = parse_cost(t.get("cost"), false);
            if bad {
                diagnostics.push("malformed_optional:totals.cost".to_string());
            }
            (p, c)
        } else {
            ("unknown".to_string(), None)
        };
        let input = parse_u64(t.get("input")).0;
        let output = parse_u64(t.get("output")).0;
        let cache_read = parse_u64(t.get("cache_read").or_else(|| t.get("cacheRead"))).0;
        let cache_write = parse_u64(t.get("cache_write").or_else(|| t.get("cacheWrite"))).0;
        let messages = parse_u64(t.get("messages").or_else(|| t.get("messageCount"))).0;
        TokscaleTotals {
            input,
            output,
            cache_read,
            cache_write,
            messages,
            tokens_total: input
                .saturating_add(output)
                .saturating_add(cache_read)
                .saturating_add(cache_write),
            cost,
            pricing,
            group_by: text_field(t, "group_by")
                .or_else(|| text_field(t, "groupBy"))
                .unwrap_or_default(),
        }
    } else {
        TokscaleTotals::default()
    };

    let available = matches!(status.as_str(), "observed" | "partial");
    let providers = aggregate_providers(&models);
    Some(TokscaleTelemetry {
        available,
        schema: TOKSCALE_SCHEMA.to_string(),
        status,
        reason,
        source,
        refreshed_at,
        totals,
        providers,
        models,
        diagnostics,
    })
}

fn row_from_cached(row: CachedModel) -> TokscaleModelRow {
    let tokens_total = row
        .input
        .saturating_add(row.output)
        .saturating_add(row.cache_read)
        .saturating_add(row.cache_write);
    TokscaleModelRow {
        client: row.client,
        agent: row.agent,
        provider: row.provider,
        model: row.model,
        input: row.input,
        output: row.output,
        cache_read: row.cache_read,
        cache_write: row.cache_write,
        reasoning: row.reasoning,
        messages: row.messages,
        tokens_total,
        pricing: row.pricing,
        cost: row.cost,
        familiar_client: row.familiar_client,
    }
}

fn apply_filter(mut telemetry: TokscaleTelemetry, filter: &UsageFilter) -> TokscaleTelemetry {
    let has_filter = [
        filter.provider.as_deref(),
        filter.agent.as_deref(),
        filter.model.as_deref(),
    ]
    .into_iter()
    .flatten()
    .any(|v| {
        let trimmed = v.trim();
        !trimmed.is_empty() && !trimmed.eq_ignore_ascii_case("all")
    });
    if !has_filter {
        return telemetry;
    }

    telemetry
        .models
        .retain(|row| row_matches_filter(row, filter));
    telemetry.providers = aggregate_providers(&telemetry.models);
    telemetry.totals = totals_from_rows(&telemetry.models, &telemetry.totals.group_by);
    telemetry
}

fn row_matches_filter(row: &TokscaleModelRow, filter: &UsageFilter) -> bool {
    let provider_ok = filter.provider.as_deref().is_none_or(|expected| {
        let trimmed = expected.trim();
        if trimmed.is_empty() || trimmed.eq_ignore_ascii_case("all") {
            return true;
        }
        row.provider
            .as_deref()
            .is_some_and(|p| p.eq_ignore_ascii_case(trimmed))
            || row.agent.as_deref().is_some_and(|a| {
                a.eq_ignore_ascii_case(trimmed)
                    || provider_pool(a).is_some_and(|pool| pool.eq_ignore_ascii_case(trimmed))
            })
            || row.client.eq_ignore_ascii_case(trimmed)
    });
    let agent_ok = filter.agent.as_deref().is_none_or(|expected| {
        let trimmed = expected.trim();
        if trimmed.is_empty() || trimmed.eq_ignore_ascii_case("all") {
            return true;
        }
        row.agent
            .as_deref()
            .is_some_and(|a| a.eq_ignore_ascii_case(trimmed))
            || row.client.eq_ignore_ascii_case(trimmed)
    });
    let model_ok = filter.model.as_deref().is_none_or(|expected| {
        let trimmed = expected.trim();
        if trimmed.is_empty() || trimmed.eq_ignore_ascii_case("all") {
            return true;
        }
        row.model.eq_ignore_ascii_case(trimmed)
    });
    provider_ok && agent_ok && model_ok
}

fn totals_from_rows(rows: &[TokscaleModelRow], group_by: &str) -> TokscaleTotals {
    let mut input = 0_u64;
    let mut output = 0_u64;
    let mut cache_read = 0_u64;
    let mut cache_write = 0_u64;
    let mut messages = 0_u64;
    let mut cost_sum = 0.0_f64;
    let mut all_known = !rows.is_empty();

    for row in rows {
        input = input.saturating_add(row.input);
        output = output.saturating_add(row.output);
        cache_read = cache_read.saturating_add(row.cache_read);
        cache_write = cache_write.saturating_add(row.cache_write);
        messages = messages.saturating_add(row.messages);
        match (row.pricing.as_str(), row.cost) {
            ("known", Some(c)) if c.is_finite() && c >= 0.0 => cost_sum += c,
            _ => all_known = false,
        }
    }
    let (pricing, cost) = if all_known {
        ("known".to_string(), Some(round_cost(cost_sum)))
    } else {
        ("unknown".to_string(), None)
    };
    TokscaleTotals {
        input,
        output,
        cache_read,
        cache_write,
        messages,
        tokens_total: input
            .saturating_add(output)
            .saturating_add(cache_read)
            .saturating_add(cache_write),
        cost,
        pricing,
        group_by: group_by.to_string(),
    }
}

fn aggregate_providers(rows: &[TokscaleModelRow]) -> Vec<TokscaleProviderSummary> {
    struct Accum {
        agent: Option<String>,
        input: u64,
        output: u64,
        cache_read: u64,
        cache_write: u64,
        messages: u64,
        model_count: usize,
        cost_sum: f64,
        all_known: bool,
    }

    let mut groups: BTreeMap<String, Accum> = BTreeMap::new();
    for row in rows {
        let provider_key = row
            .provider
            .as_deref()
            .filter(|p| !p.is_empty() && *p != "unknown")
            .or_else(|| row.agent.as_deref().and_then(provider_pool))
            .or(row.agent.as_deref())
            .unwrap_or(row.client.as_str())
            .to_string();
        let entry = groups.entry(provider_key).or_insert_with(|| Accum {
            agent: row.agent.clone(),
            input: 0,
            output: 0,
            cache_read: 0,
            cache_write: 0,
            messages: 0,
            model_count: 0,
            cost_sum: 0.0,
            all_known: true,
        });
        if entry.agent.is_none() && row.agent.is_some() {
            entry.agent.clone_from(&row.agent);
        }
        entry.input = entry.input.saturating_add(row.input);
        entry.output = entry.output.saturating_add(row.output);
        entry.cache_read = entry.cache_read.saturating_add(row.cache_read);
        entry.cache_write = entry.cache_write.saturating_add(row.cache_write);
        entry.messages = entry.messages.saturating_add(row.messages);
        entry.model_count += 1;
        match (row.pricing.as_str(), row.cost) {
            ("known", Some(c)) if c.is_finite() && c >= 0.0 => entry.cost_sum += c,
            _ => entry.all_known = false,
        }
    }

    let mut out: Vec<TokscaleProviderSummary> = groups
        .into_iter()
        .map(|(provider, acc)| {
            let tokens_total = acc
                .input
                .saturating_add(acc.output)
                .saturating_add(acc.cache_read)
                .saturating_add(acc.cache_write);
            let (pricing, cost) = if acc.all_known {
                ("known".to_string(), Some(round_cost(acc.cost_sum)))
            } else {
                ("unknown".to_string(), None)
            };
            TokscaleProviderSummary {
                provider,
                agent: acc.agent,
                input: acc.input,
                output: acc.output,
                cache_read: acc.cache_read,
                cache_write: acc.cache_write,
                tokens_total,
                messages: acc.messages,
                model_count: acc.model_count,
                cost,
                pricing,
            }
        })
        .collect();
    out.sort_by(|left, right| {
        right
            .tokens_total
            .cmp(&left.tokens_total)
            .then_with(|| left.provider.cmp(&right.provider))
    });
    out
}

fn round_cost(value: f64) -> f64 {
    (value * 1_000_000_000.0).round() / 1_000_000_000.0
}

fn client_to_agent(client: &str) -> Option<&'static str> {
    match client {
        "claude" => Some("claude"),
        "codex" | "openai" | "chatgpt" => Some("codex"),
        "grok" | "xai" => Some("grok"),
        "cursor" => Some("cursor"),
        "copilot" => Some("copilot"),
        "kimi" => Some("kimi"),
        "junie" => Some("junie"),
        "omp" => Some("omp"),
        "antigravity"
        | "antigravity-cli"
        | "antigravity-extension"
        | "gemini"
        | "agy"
        | "google" => Some("agy"),
        _ => None,
    }
}

fn text_field(obj: &serde_json::Map<String, Value>, key: &str) -> Option<String> {
    let raw = obj.get(key)?;
    let s = match raw {
        Value::Null => return None,
        Value::String(s) => s.clone(),
        other => other.to_string(),
    };
    let cleaned = s.replace('\0', "").trim().to_string();
    if cleaned.is_empty() {
        None
    } else {
        Some(cleaned)
    }
}

fn parse_u64(value: Option<&Value>) -> (u64, bool) {
    let Some(value) = value else {
        return (0, false);
    };
    match value {
        Value::Null => (0, false),
        Value::String(s) if s.trim().is_empty() => (0, false),
        Value::Bool(_) => (0, true),
        Value::Number(n) => {
            if let Some(u) = n.as_u64() {
                (u, false)
            } else if let Some(f) = n.as_f64() {
                if f.is_finite() && f >= 0.0 {
                    (f as u64, false)
                } else {
                    (0, true)
                }
            } else {
                (0, true)
            }
        }
        Value::String(s) => match s.trim().parse::<u64>() {
            Ok(u) => (u, false),
            Err(_) => (0, true),
        },
        _ => (0, true),
    }
}

fn parse_cost(value: Option<&Value>, unpriced: bool) -> (String, Option<f64>, bool) {
    if unpriced {
        return ("unknown".to_string(), None, false);
    }
    let Some(value) = value else {
        return ("unknown".to_string(), None, false);
    };
    match value {
        Value::Null => ("unknown".to_string(), None, false),
        Value::String(s) if s.trim().is_empty() => ("unknown".to_string(), None, false),
        Value::Bool(_) => ("unknown".to_string(), None, true),
        Value::Number(n) => match n.as_f64() {
            Some(v) if v.is_finite() && v >= 0.0 => ("known".to_string(), Some(v), false),
            _ => ("unknown".to_string(), None, true),
        },
        Value::String(s) => match s.trim().parse::<f64>() {
            Ok(v) if v.is_finite() && v >= 0.0 => ("known".to_string(), Some(v), false),
            _ => ("unknown".to_string(), None, true),
        },
        _ => ("unknown".to_string(), None, true),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::sync::atomic::{AtomicU64, Ordering};

    fn temp_dir(label: &str) -> PathBuf {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        let nonce = NEXT.fetch_add(1, Ordering::Relaxed);
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .expect("clock")
            .as_nanos();
        // nosemgrep: rust.lang.security.temp-dir.temp-dir -- exclusive mode0700 directory below rejects existing paths and symlinks before fixture writes.
        let path = env::temp_dir().join(format!(
            "vc-tokscale-{label}-{}-{nanos}-{nonce}",
            std::process::id()
        ));
        let mut builder = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        builder.create(&path).expect("private temp dir");
        path
    }

    fn healthy_models_json() -> Value {
        json!({
            "groupBy": "client,model",
            "entries": [
                {
                    "client": "claude",
                    "model": "claude-opus-5-5",
                    "provider": "anthropic",
                    "input": 1600,
                    "output": 440,
                    "cacheRead": 90,
                    "cacheWrite": 20,
                    "reasoning": 0,
                    "messageCount": 2,
                    "cost": 0.0
                },
                {
                    "client": "codex",
                    "model": "gpt-6.2-astra",
                    "provider": "openai",
                    "input": 1950,
                    "output": 500,
                    "cacheRead": 150,
                    "cacheWrite": 0,
                    "reasoning": 0,
                    "messageCount": 1,
                    "cost": 1.25
                },
                {
                    "client": "grok",
                    "model": "grok-4.7",
                    "provider": "xai",
                    "input": 800,
                    "output": 220,
                    "cacheRead": 40,
                    "cacheWrite": 0,
                    "reasoning": 0,
                    "messageCount": 1,
                    "cost": 0.0
                }
            ],
            "totalInput": 4350,
            "totalOutput": 1160,
            "totalCacheRead": 280,
            "totalCacheWrite": 20,
            "totalMessages": 4,
            "totalCost": 1.25
        })
    }

    #[test]
    fn missing_binary_fails_open_without_panicking() {
        let root = temp_dir("missing-bin");
        let home = root.join("vc");
        let host = root.join("host");
        let empty_bin = root.join("empty-bin");
        fs::create_dir_all(&home).unwrap();
        fs::create_dir_all(&host).unwrap();
        fs::create_dir_all(&empty_bin).unwrap();

        let env = [
            ("PATH", empty_bin.to_string_lossy().into_owned()),
            ("HOME", host.to_string_lossy().into_owned()),
            (
                "VIBECRAFTED_TOKSCALE_HOME",
                host.to_string_lossy().into_owned(),
            ),
        ];
        let outcome = collect_with_lookup(&home, env);
        assert_eq!(outcome.status, "absent");
        assert_eq!(outcome.reason, "cli_absent");

        let report = read_report(&home, &UsageFilter::default());
        assert!(!report.available);
        assert_eq!(report.status, "absent");
        assert_eq!(report.reason, "cli_absent");
        assert!(report.models.is_empty());
        assert_eq!(report.totals.pricing, "unknown");
        assert_eq!(report.totals.cost, None);
        fs::remove_dir_all(root).ok();
    }

    #[test]
    #[cfg(unix)]
    fn healthy_stub_tokscale_collects_providers_models_and_preserves_zero_cost() {
        use std::os::unix::fs::PermissionsExt;

        let root = temp_dir("healthy");
        let home = root.join("vc");
        let host = root.join("host");
        let bin = root.join("tokscale");
        fs::create_dir_all(&home).unwrap();
        fs::create_dir_all(&host).unwrap();

        let payload = serde_json::to_string(&healthy_models_json()).unwrap();
        let script = format!(
            "#!/bin/sh\nprintf '  scanning...\\n' >&2\nprintf '%s\\n' '{}'\n",
            payload.replace('\'', "'\\''")
        );
        fs::write(&bin, script).unwrap();
        fs::set_permissions(&bin, fs::Permissions::from_mode(0o700)).unwrap();

        let env = [
            ("HOME", host.to_string_lossy().into_owned()),
            (
                "VIBECRAFTED_TOKSCALE_HOME",
                host.to_string_lossy().into_owned(),
            ),
            (
                "VIBECRAFTED_TOKSCALE_BIN",
                bin.to_string_lossy().into_owned(),
            ),
        ];
        let outcome = collect_with_lookup(&home, env);
        assert_eq!(outcome.status, "observed");
        assert_eq!(outcome.reason, "models_ok");

        let report = read_report(&home, &UsageFilter::default());
        assert!(report.available);
        assert_eq!(report.status, "observed");
        assert_eq!(report.source, "tokscale.cli");
        assert!(report.refreshed_at.is_some());
        assert_eq!(report.totals.input, 4350);
        assert_eq!(report.totals.output, 1160);
        assert_eq!(report.totals.cache_read, 280);
        assert_eq!(report.totals.cache_write, 20);
        assert_eq!(report.totals.tokens_total, 5810);
        assert_eq!(report.totals.messages, 4);
        assert_eq!(report.totals.pricing, "known");
        assert_eq!(report.totals.cost, Some(1.25));
        assert_eq!(report.models.len(), 3);
        assert_eq!(report.providers.len(), 3);

        let claude = report
            .models
            .iter()
            .find(|m| m.agent.as_deref() == Some("claude"))
            .expect("claude model");
        assert_eq!(claude.pricing, "known");
        assert_eq!(claude.cost, Some(0.0));

        let anthropic = report
            .providers
            .iter()
            .find(|p| p.provider == "anthropic")
            .expect("anthropic provider");
        assert_eq!(anthropic.pricing, "known");
        assert_eq!(anthropic.cost, Some(0.0));
        assert_eq!(anthropic.tokens_total, 2150);

        let serialized = serde_json::to_string(&report).unwrap();
        assert!(!serialized.contains(&host.to_string_lossy().to_string()));
        assert!(!serialized.contains(&home.to_string_lossy().to_string()));
        fs::remove_dir_all(root).ok();
    }

    #[test]
    #[cfg(unix)]
    fn unpriced_stderr_marker_turns_zero_cost_into_unknown() {
        use std::os::unix::fs::PermissionsExt;

        let root = temp_dir("unpriced");
        let home = root.join("vc");
        let host = root.join("host");
        let bin = root.join("tokscale");
        fs::create_dir_all(&home).unwrap();
        fs::create_dir_all(&host).unwrap();

        let payload = serde_json::to_string(&healthy_models_json()).unwrap();
        let script = format!(
            "#!/bin/sh\nprintf 'tokscale: cost totals may be incomplete (unpriced)\\n' >&2\nprintf '%s\\n' '{}'\n",
            payload.replace('\'', "'\\''")
        );
        fs::write(&bin, script).unwrap();
        fs::set_permissions(&bin, fs::Permissions::from_mode(0o700)).unwrap();

        let env = [
            ("HOME", host.to_string_lossy().into_owned()),
            (
                "VIBECRAFTED_TOKSCALE_HOME",
                host.to_string_lossy().into_owned(),
            ),
            (
                "VIBECRAFTED_TOKSCALE_BIN",
                bin.to_string_lossy().into_owned(),
            ),
        ];
        let outcome = collect_with_lookup(&home, env);
        assert_eq!(outcome.status, "partial");
        assert_eq!(outcome.reason, "unpriced_or_stale_pricing");

        let report = read_report(&home, &UsageFilter::default());
        assert!(report.available);
        assert_eq!(report.status, "partial");
        assert_eq!(report.totals.pricing, "unknown");
        assert_eq!(report.totals.cost, None);
        assert!(
            report
                .models
                .iter()
                .all(|m| m.pricing == "unknown" && m.cost.is_none())
        );
        assert!(
            report
                .providers
                .iter()
                .all(|p| p.pricing == "unknown" && p.cost.is_none())
        );
        fs::remove_dir_all(root).ok();
    }

    #[test]
    #[cfg(unix)]
    fn malformed_json_and_timeout_fail_open_and_retain_prior_cache() {
        use std::os::unix::fs::PermissionsExt;

        let root = temp_dir("malformed-timeout");
        let home = root.join("vc");
        let host = root.join("host");
        let bin = root.join("tokscale");
        fs::create_dir_all(&home).unwrap();
        fs::create_dir_all(&host).unwrap();

        // 1. Malformed JSON with no prior cache -> error, non-crashing.
        fs::write(&bin, "#!/bin/sh\nprintf 'not-json\\n'\n").unwrap();
        fs::set_permissions(&bin, fs::Permissions::from_mode(0o700)).unwrap();
        let env = [
            ("HOME", host.to_string_lossy().into_owned()),
            (
                "VIBECRAFTED_TOKSCALE_HOME",
                host.to_string_lossy().into_owned(),
            ),
            (
                "VIBECRAFTED_TOKSCALE_BIN",
                bin.to_string_lossy().into_owned(),
            ),
        ];
        let bad = collect_with_lookup(&home, env.clone());
        assert_eq!(bad.status, "error");
        assert_eq!(bad.reason, "models_malformed_json");
        let report = read_report(&home, &UsageFilter::default());
        assert!(!report.available);
        assert_eq!(report.status, "error");

        // 2. Healthy run populates cache.
        let payload = serde_json::to_string(&healthy_models_json()).unwrap();
        let ok_script = format!(
            "#!/bin/sh\nprintf '%s\\n' '{}'\n",
            payload.replace('\'', "'\\''")
        );
        fs::write(&bin, ok_script).unwrap();
        let ok = collect_with_lookup(&home, env.clone());
        assert_eq!(ok.status, "observed");

        // 3. Slow/hanging binary hits bounded timeout -> retains prior cache cleanly.
        fs::write(&bin, "#!/bin/sh\nsleep 5\n").unwrap();
        let timeout_env = [
            ("HOME", host.to_string_lossy().into_owned()),
            (
                "VIBECRAFTED_TOKSCALE_HOME",
                host.to_string_lossy().into_owned(),
            ),
            (
                "VIBECRAFTED_TOKSCALE_BIN",
                bin.to_string_lossy().into_owned(),
            ),
            ("VIBECRAFTED_TOKSCALE_TIMEOUT_S", "0.1".to_string()),
        ];
        let retained = collect_with_lookup(&home, timeout_env);
        assert_eq!(retained.status, "observed");
        let report = read_report(&home, &UsageFilter::default());
        assert!(report.available);
        assert_eq!(report.models.len(), 3);
        assert!(
            report
                .diagnostics
                .iter()
                .any(|d| d == "refresh_failed_kept_cache:models_timeout")
        );
        fs::remove_dir_all(root).ok();
    }

    #[test]
    fn filter_scopes_models_providers_and_totals() {
        let root = temp_dir("filter");
        let home = root.join("vc");
        let dir = home.join("telemetry/tokscale");
        fs::create_dir_all(&dir).unwrap();
        fs::write(
            dir.join("models.json"),
            serde_json::to_vec(&healthy_models_json()).unwrap(),
        )
        .unwrap();

        let filtered = read_report(
            &home,
            &UsageFilter {
                provider: Some("anthropic".to_string()),
                ..UsageFilter::default()
            },
        );
        assert_eq!(filtered.models.len(), 1);
        assert_eq!(filtered.models[0].model, "claude-opus-5-5");
        assert_eq!(filtered.providers.len(), 1);
        assert_eq!(filtered.providers[0].provider, "anthropic");
        assert_eq!(filtered.totals.pricing, "known");
        assert_eq!(filtered.totals.cost, Some(0.0));
        assert_eq!(filtered.totals.tokens_total, 2150);
        fs::remove_dir_all(root).ok();
    }

    #[test]
    #[cfg(unix)]
    fn unchanged_store_skips_tokscale_respawn_and_picks_up_new_session_files() {
        use std::os::unix::fs::PermissionsExt;

        let root = temp_dir("cache-hit");
        let home = root.join("vc");
        let host = root.join("host");
        let bin = root.join("tokscale");
        let projects = host.join(".claude/projects/p");
        fs::create_dir_all(&home).unwrap();
        fs::create_dir_all(&projects).unwrap();
        fs::write(projects.join("s1.jsonl"), "{}\n").unwrap();

        let payload = serde_json::to_string(&healthy_models_json()).unwrap();
        let script = format!(
            "#!/bin/sh\nprintf '%s\\n' '{}'\n",
            payload.replace('\'', "'\\''")
        );
        fs::write(&bin, script).unwrap();
        fs::set_permissions(&bin, fs::Permissions::from_mode(0o700)).unwrap();

        let env = [
            ("HOME", host.to_string_lossy().into_owned()),
            (
                "VIBECRAFTED_TOKSCALE_HOME",
                host.to_string_lossy().into_owned(),
            ),
            (
                "VIBECRAFTED_TOKSCALE_BIN",
                bin.to_string_lossy().into_owned(),
            ),
        ];

        TOKSCALE_SPAWN_COUNT.with(|c| c.set(0));
        let first = collect_with_lookup_trust(&home, env.clone(), Duration::ZERO);
        assert_eq!(first.status, "observed");
        assert_eq!(TOKSCALE_SPAWN_COUNT.with(std::cell::Cell::get), 1);

        // Repeat with unchanged stores, binary, and destination -> cache hit, no spawn.
        let second = collect_with_lookup_trust(&home, env.clone(), Duration::ZERO);
        assert_eq!(second.status, "observed");
        assert_eq!(TOKSCALE_SPAWN_COUNT.with(std::cell::Cell::get), 1);

        // Add a new session file -> store digest changes -> respawns immediately.
        fs::write(projects.join("s2.jsonl"), "{}\n").unwrap();
        let third = collect_with_lookup_trust(&home, env, Duration::ZERO);
        assert_eq!(third.status, "observed");
        assert_eq!(TOKSCALE_SPAWN_COUNT.with(std::cell::Cell::get), 2);

        fs::remove_dir_all(root).ok();
    }

    #[test]
    #[cfg(unix)]
    fn refresh_cooldown_skips_tokscale_respawn_when_active_store_mutates_and_across_restart() {
        use std::os::unix::fs::PermissionsExt;

        let root = temp_dir("refresh-cooldown");
        let home = root.join("vc");
        let host = root.join("host");
        let bin = root.join("tokscale");
        let projects = host.join(".claude/projects/p");
        fs::create_dir_all(&home).unwrap();
        fs::create_dir_all(&projects).unwrap();
        fs::write(projects.join("s1.jsonl"), "{}\n").unwrap();

        let payload = serde_json::to_string(&healthy_models_json()).unwrap();
        let script = format!(
            "#!/bin/sh\nprintf '%s\\n' '{}'\n",
            payload.replace('\'', "'\\''")
        );
        fs::write(&bin, script).unwrap();
        fs::set_permissions(&bin, fs::Permissions::from_mode(0o700)).unwrap();

        let cooldown_env = [
            ("HOME", host.to_string_lossy().into_owned()),
            (
                "VIBECRAFTED_TOKSCALE_HOME",
                host.to_string_lossy().into_owned(),
            ),
            (
                "VIBECRAFTED_TOKSCALE_BIN",
                bin.to_string_lossy().into_owned(),
            ),
            (
                "VIBECRAFTED_TOKSCALE_REFRESH_INTERVAL_S",
                "1800".to_string(),
            ),
        ];

        TOKSCALE_SPAWN_COUNT.with(|c| c.set(0));
        let first = collect_with_lookup_trust(&home, cooldown_env.clone(), Duration::ZERO);
        assert_eq!(first.status, "observed");
        assert_eq!(TOKSCALE_SPAWN_COUNT.with(std::cell::Cell::get), 1);

        // Active session store mutates inside the cooldown window -> no respawn.
        fs::write(projects.join("s2.jsonl"), "{}\n").unwrap();
        let second = collect_with_lookup_trust(&home, cooldown_env.clone(), Duration::ZERO);
        assert_eq!(second.status, "observed");
        assert_eq!(TOKSCALE_SPAWN_COUNT.with(std::cell::Cell::get), 1);

        // Simulated vc-server restart (in-memory cache cleared) while on-disk models.json is still
        // fresh inside the cooldown window -> no respawn even when store mutates.
        TOKSCALE_COLLECT_CACHE
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .remove(&cache_path(&home));
        fs::write(projects.join("s3.jsonl"), "{}\n").unwrap();
        let third = collect_with_lookup_trust(&home, cooldown_env, Duration::ZERO);
        assert_eq!(third.status, "observed");
        assert_eq!(TOKSCALE_SPAWN_COUNT.with(std::cell::Cell::get), 1);

        // Setting VIBECRAFTED_TOKSCALE_REFRESH_INTERVAL_S=0 disables cooldown -> respawns.
        let unthrottled_env = [
            ("HOME", host.to_string_lossy().into_owned()),
            (
                "VIBECRAFTED_TOKSCALE_HOME",
                host.to_string_lossy().into_owned(),
            ),
            (
                "VIBECRAFTED_TOKSCALE_BIN",
                bin.to_string_lossy().into_owned(),
            ),
            ("VIBECRAFTED_TOKSCALE_REFRESH_INTERVAL_S", "0".to_string()),
        ];
        let fourth = collect_with_lookup_trust(&home, unthrottled_env, Duration::ZERO);
        assert_eq!(fourth.status, "observed");
        assert_eq!(TOKSCALE_SPAWN_COUNT.with(std::cell::Cell::get), 2);

        fs::remove_dir_all(root).ok();
    }

    #[cfg(unix)]
    fn forget_tokscale_collection(home: &Path) {
        TOKSCALE_COLLECT_CACHE
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .remove(&cache_path(home));
    }

    #[test]
    #[cfg(unix)]
    fn persisted_cooldown_is_scoped_to_the_collector_and_source() {
        use std::os::unix::fs::PermissionsExt;

        let root = temp_dir("restart-identity");
        let home = root.join("vc");
        let a = root.join("source-a");
        let b = root.join("source-b");
        let bin = root.join("tokscale");
        let other_bin = root.join("another").join("tokscale");
        fs::create_dir_all(other_bin.parent().unwrap()).unwrap();
        for (dir, total) in [(&a, 11), (&b, 37)] {
            fs::create_dir_all(dir).unwrap();
            let payload = json!({
                "entries": [{"client":"codex","model":"fixture","input":total,"cost":0.0}],
                "totalInput": total, "totalCost": 0.0
            });
            fs::write(dir.join("fixture.json"), payload.to_string()).unwrap();
        }
        let write_stub = |path: &Path, script: &str| {
            fs::write(path, script).unwrap();
            fs::set_permissions(path, fs::Permissions::from_mode(0o700)).unwrap();
        };
        let script = "#!/bin/sh\ncat \"$3/fixture.json\"\n";
        write_stub(&bin, script);
        write_stub(&other_bin, script);
        let mut vars = BTreeMap::from([
            ("HOME", root.to_string_lossy().into_owned()),
            (
                "VIBECRAFTED_TOKSCALE_HOME",
                a.to_string_lossy().into_owned(),
            ),
            (
                "VIBECRAFTED_TOKSCALE_BIN",
                bin.to_string_lossy().into_owned(),
            ),
            (
                "VIBECRAFTED_TOKSCALE_REFRESH_INTERVAL_S",
                "1800".to_string(),
            ),
        ]);
        let collect_once = |vars: &BTreeMap<&str, String>, expected_input, spawns| {
            let outcome = collect_with_lookup_trust(&home, vars, Duration::ZERO);
            assert_eq!(outcome.status, "observed");
            let report = read_report(&home, &UsageFilter::default());
            assert_eq!(report.totals.input, expected_input);
            assert_eq!(TOKSCALE_SPAWN_COUNT.with(std::cell::Cell::get), spawns);
        };
        TOKSCALE_SPAWN_COUNT.with(|c| c.set(0));
        TOKSCALE_DIGEST_COUNT.with(|c| c.set(0));
        collect_once(&vars, 11, 1);
        forget_tokscale_collection(&home);
        vars.insert(
            "VIBECRAFTED_TOKSCALE_HOME",
            b.to_string_lossy().into_owned(),
        );
        collect_once(&vars, 37, 2);
        forget_tokscale_collection(&home);
        collect_once(&vars, 37, 2);
        vars.insert(
            "VIBECRAFTED_TOKSCALE_BIN",
            other_bin.to_string_lossy().into_owned(),
        );
        collect_once(&vars, 37, 3);
        forget_tokscale_collection(&home);
        write_stub(
            &other_bin,
            "#!/bin/sh\n# replacement\ncat \"$3/fixture.json\"\n",
        );
        collect_once(&vars, 37, 4);
        forget_tokscale_collection(&home);
        vars.insert("VIBECRAFTED_TOKSCALE_TIMEOUT_S", "10".to_string());
        collect_once(&vars, 37, 5);
        vars.insert("CODEX_HOME", a.to_string_lossy().into_owned());
        collect_once(&vars, 37, 6);
        forget_tokscale_collection(&home);
        vars.insert("CODEX_HOME", b.to_string_lossy().into_owned());
        collect_once(&vars, 37, 7);

        let dest = cache_path(&home);
        let cache = fs::read_to_string(&dest).unwrap();
        assert!(!cache.contains(root.to_string_lossy().as_ref()));
        let mut legacy: Value = serde_json::from_str(&cache).unwrap();
        legacy["provenance"]
            .as_object_mut()
            .unwrap()
            .remove("collection_identity");
        fs::write(&dest, legacy.to_string()).unwrap();
        forget_tokscale_collection(&home);
        collect_once(&vars, 37, 8);
        forget_tokscale_collection(&home);
        collect_once(&vars, 37, 8);
        assert_eq!(TOKSCALE_DIGEST_COUNT.with(std::cell::Cell::get), 8);
        forget_tokscale_collection(&home);
        fs::remove_dir_all(root).ok();
    }

    #[test]
    #[cfg(unix)]
    fn persisted_cooldown_uses_effective_paths_and_never_adopts_an_import() {
        use std::os::unix::fs::{PermissionsExt, symlink};
        let root = temp_dir("restart-overrides");
        let home = root.join("vc");
        let source = root.join("store");
        let other = root.join("other");
        let provider = root.join("provider");
        let bin = root.join("tokscale");
        fs::create_dir_all(&source).unwrap();
        fs::create_dir_all(&other).unwrap();
        symlink(&source, &provider).unwrap();
        fs::write(
            &bin,
            format!("#!/bin/sh\nprintf '%s\\n' '{}'\n", healthy_models_json()),
        )
        .unwrap();
        fs::set_permissions(&bin, fs::Permissions::from_mode(0o700)).unwrap();
        let mut vars = BTreeMap::from([
            ("HOME", root.to_string_lossy().into_owned()),
            (
                "VIBECRAFTED_TOKSCALE_HOME",
                source.to_string_lossy().into_owned(),
            ),
            (
                "VIBECRAFTED_TOKSCALE_BIN",
                bin.to_string_lossy().into_owned(),
            ),
            ("CODEX_HOME", provider.to_string_lossy().into_owned()),
        ]);
        let restart = |vars: &BTreeMap<&str, String>, spawns| {
            forget_tokscale_collection(&home);
            let result = collect_with_lookup(&home, vars);
            assert_eq!(result.status, "observed");
            assert_eq!(TOKSCALE_SPAWN_COUNT.with(std::cell::Cell::get), spawns);
        };
        TOKSCALE_SPAWN_COUNT.with(|c| c.set(0));
        restart(&vars, 1);
        // The child's isolated source home replaces these parent variables.
        vars.insert(
            "XDG_CACHE_HOME",
            root.join("ignored").to_string_lossy().into_owned(),
        );
        vars.insert(
            "TOKSCALE_HOME",
            root.join("ignored").to_string_lossy().into_owned(),
        );
        restart(&vars, 1);
        fs::remove_file(&provider).unwrap();
        symlink(&other, &provider).unwrap();
        restart(&vars, 2);

        // Importing the collector's own file as JSON must strip refresh authority.
        let import = root.join("import.json");
        fs::copy(cache_path(&home), &import).unwrap();
        vars.insert(
            "VIBECRAFTED_TOKSCALE_JSON",
            import.to_string_lossy().into_owned(),
        );
        restart(&vars, 2);
        vars.remove("VIBECRAFTED_TOKSCALE_JSON");
        restart(&vars, 3);

        // The same home may be inherited or isolated. Only the latter forces
        // TOKSCALE_HOME and XDG directories into the child's environment.
        vars.remove("XDG_CACHE_HOME");
        vars.remove("TOKSCALE_HOME");
        vars.insert("HOME", source.to_string_lossy().into_owned());
        restart(&vars, 4);
        let data = root.join("data,blue");
        symlink(&source, &data).unwrap();
        vars.insert("XDG_DATA_HOME", data.to_string_lossy().into_owned());
        restart(&vars, 5);
        fs::remove_file(&data).unwrap();
        symlink(&other, &data).unwrap();
        restart(&vars, 6);

        // Different spellings of the same store must preserve its good
        // reading, including when a replacement collector fails.
        vars.insert("CODEX_HOME", format!("{}/", provider.display()));
        restart(&vars, 6);
        vars.insert("CODEX_HOME", other.to_string_lossy().into_owned());
        fs::write(&bin, "#!/bin/sh\nexit 1\n").unwrap();
        restart(&vars, 7);
        assert!(read_report(&home, &UsageFilter::default()).available);

        // A failed refresh for a different source cannot return the previous totals.
        vars.insert(
            "VIBECRAFTED_TOKSCALE_HOME",
            other.to_string_lossy().into_owned(),
        );
        forget_tokscale_collection(&home);
        assert_eq!(collect_with_lookup(&home, &vars).status, "error");
        assert!(!read_report(&home, &UsageFilter::default()).available);
        forget_tokscale_collection(&home);
        fs::remove_dir_all(root).ok();
    }

    #[test]
    #[cfg(unix)]
    fn transient_error_is_not_pinned_for_refresh_cooldown() {
        use std::os::unix::fs::PermissionsExt;

        let root = temp_dir("tokscale-error-not-pinned");
        let home = root.join("vc-home");
        let host = root.join("host");
        let projects = host.join(".claude").join("projects");
        fs::create_dir_all(&projects).unwrap();
        fs::write(projects.join("s1.jsonl"), "{}\n").unwrap();
        let bin = root.join("fake-tokscale");
        let flag = root.join("fail-once");
        fs::write(&flag, "1").unwrap();

        let payload = serde_json::to_string(&healthy_models_json()).unwrap();
        let script = format!(
            "#!/bin/sh\nif [ -f '{}' ]; then rm -f '{}'; exit 1; fi\nprintf '%s\\n' '{}'\n",
            flag.display(),
            flag.display(),
            payload.replace('\'', "'\\''")
        );
        fs::write(&bin, script).unwrap();
        fs::set_permissions(&bin, fs::Permissions::from_mode(0o700)).unwrap();

        let cooldown_env = [
            ("HOME", host.to_string_lossy().into_owned()),
            (
                "VIBECRAFTED_TOKSCALE_HOME",
                host.to_string_lossy().into_owned(),
            ),
            (
                "VIBECRAFTED_TOKSCALE_BIN",
                bin.to_string_lossy().into_owned(),
            ),
            (
                "VIBECRAFTED_TOKSCALE_REFRESH_INTERVAL_S",
                "1800".to_string(),
            ),
        ];

        TOKSCALE_SPAWN_COUNT.with(|c| c.set(0));
        let first = collect_with_lookup_trust(&home, cooldown_env.clone(), Duration::ZERO);
        assert_eq!(first.status, "error");
        assert_eq!(TOKSCALE_SPAWN_COUNT.with(std::cell::Cell::get), 1);

        // Store mutates after a transient error -> cooldown must NOT pin "error" for 30m.
        fs::write(projects.join("s2.jsonl"), "{}\n").unwrap();
        let second = collect_with_lookup_trust(&home, cooldown_env.clone(), Duration::ZERO);
        assert_eq!(second.status, "observed");
        assert_eq!(TOKSCALE_SPAWN_COUNT.with(std::cell::Cell::get), 2);

        fs::remove_dir_all(root).ok();
    }

    #[test]
    fn tokscale_store_digest_ignores_antigravity_cli_brain_and_tracks_conversations() {
        let root = temp_dir("tokscale-gemini-scope");
        let host = root.join("host");
        let brain_dir = host
            .join(".gemini")
            .join("antigravity-cli")
            .join("brain")
            .join("conv-huge")
            .join(".system_generated");
        let conv_dir = host
            .join(".gemini")
            .join("antigravity-cli")
            .join("conversations");
        let gemini_tmp = host.join(".gemini").join("tmp").join("proj").join("chats");
        fs::create_dir_all(&brain_dir).unwrap();
        fs::create_dir_all(&conv_dir).unwrap();
        fs::create_dir_all(&gemini_tmp).unwrap();

        let env_map = BTreeMap::from([("HOME".to_string(), host.to_string_lossy().into_owned())]);
        let (baseline, _) = tokscale_store_digest(&host, &env_map, Duration::ZERO);

        // Brain logs/artifacts under ~/.gemini/antigravity-cli/brain must NEVER be walked.
        fs::write(brain_dir.join("step-output.json"), "{\"blob\":1}\n").unwrap();
        let (after_brain, _) = tokscale_store_digest(&host, &env_map, Duration::ZERO);
        assert_eq!(
            baseline, after_brain,
            "tokscale_store_digest must ignore ~/.gemini/antigravity-cli/brain artifacts"
        );

        // Real Antigravity conversation DBs and Gemini CLI tmp sessions MUST affect the digest.
        fs::write(conv_dir.join("live.db"), b"sqlite-bytes").unwrap();
        let (after_conv, _) = tokscale_store_digest(&host, &env_map, Duration::ZERO);
        assert_ne!(
            after_brain, after_conv,
            "tokscale_store_digest must track ~/.gemini/antigravity-cli/conversations/*.db"
        );

        fs::write(gemini_tmp.join("session-1.json"), "{}\n").unwrap();
        let (after_tmp, _) = tokscale_store_digest(&host, &env_map, Duration::ZERO);
        assert_ne!(
            after_conv, after_tmp,
            "tokscale_store_digest must track ~/.gemini/tmp sessions"
        );

        fs::remove_dir_all(root).ok();
    }

    #[test]
    #[cfg(unix)]
    fn tokscale_timeout_backoff_skips_store_digest_before_cooldown_expires() {
        use std::os::unix::fs::PermissionsExt;

        let root = temp_dir("tokscale-timeout-skips-digest");
        let home = root.join("vc-home");
        let host = root.join("host");
        let projects = host.join(".claude").join("projects");
        fs::create_dir_all(&projects).unwrap();
        fs::write(projects.join("s1.jsonl"), "{}\n").unwrap();

        let bin = root.join("slow-tokscale");
        fs::write(&bin, "#!/bin/sh\nsleep 2\n").unwrap();
        fs::set_permissions(&bin, fs::Permissions::from_mode(0o700)).unwrap();

        let env = [
            ("HOME", host.to_string_lossy().into_owned()),
            (
                "VIBECRAFTED_TOKSCALE_HOME",
                host.to_string_lossy().into_owned(),
            ),
            (
                "VIBECRAFTED_TOKSCALE_BIN",
                bin.to_string_lossy().into_owned(),
            ),
            ("VIBECRAFTED_TOKSCALE_TIMEOUT_S", "1".to_string()),
        ];

        TOKSCALE_SPAWN_COUNT.with(|c| c.set(0));
        TOKSCALE_DIGEST_COUNT.with(|c| c.set(0));
        let first = collect_with_lookup_trust(&home, env.clone(), Duration::ZERO);
        assert_eq!(first.reason, "models_timeout");
        assert_eq!(TOKSCALE_SPAWN_COUNT.with(std::cell::Cell::get), 1);
        assert_eq!(TOKSCALE_DIGEST_COUNT.with(std::cell::Cell::get), 1);

        // Second call during TIMEOUT_RETRY_COOLDOWN must return cached timeout WITHOUT
        // re-walking session stores via tokscale_store_digest.
        let second = collect_with_lookup_trust(&home, env, Duration::ZERO);
        assert_eq!(second.reason, "models_timeout");
        assert_eq!(TOKSCALE_SPAWN_COUNT.with(std::cell::Cell::get), 1);
        assert_eq!(
            TOKSCALE_DIGEST_COUNT.with(std::cell::Cell::get),
            1,
            "steady_timeout_backoff must short-circuit BEFORE tokscale_store_digest"
        );

        fs::remove_dir_all(root).ok();
    }

    #[test]
    #[cfg(unix)]
    fn tokscale_timeout_retries_after_cooldown_even_when_store_is_unchanged() {
        use std::os::unix::fs::PermissionsExt;

        let root = temp_dir("tokscale-timeout-retries-after-cooldown");
        let home = root.join("vc-home");
        let host = root.join("host");
        let projects = host.join(".claude").join("projects");
        fs::create_dir_all(&projects).unwrap();
        fs::write(projects.join("s1.jsonl"), "{}\n").unwrap();

        let flag = root.join("timeout-once");
        fs::write(&flag, "1").unwrap();
        let bin = root.join("timeout-then-ok-tokscale");
        let payload = serde_json::to_string(&healthy_models_json()).unwrap();
        let script = format!(
            "#!/bin/sh\nif [ -f '{}' ]; then rm -f '{}'; sleep 2; exit 0; fi\nprintf '%s\\n' '{}'\n",
            flag.display(),
            flag.display(),
            payload.replace('\'', "'\\''")
        );
        fs::write(&bin, script).unwrap();
        fs::set_permissions(&bin, fs::Permissions::from_mode(0o700)).unwrap();

        let env = [
            ("HOME", host.to_string_lossy().into_owned()),
            (
                "VIBECRAFTED_TOKSCALE_HOME",
                host.to_string_lossy().into_owned(),
            ),
            (
                "VIBECRAFTED_TOKSCALE_BIN",
                bin.to_string_lossy().into_owned(),
            ),
            ("VIBECRAFTED_TOKSCALE_TIMEOUT_S", "1".to_string()),
        ];

        TOKSCALE_SPAWN_COUNT.with(|c| c.set(0));
        let first = collect_with_lookup_trust(&home, env.clone(), Duration::ZERO);
        assert_eq!(first.reason, "models_timeout");
        assert_eq!(TOKSCALE_SPAWN_COUNT.with(std::cell::Cell::get), 1);

        // Expire TIMEOUT_RETRY_COOLDOWN without modifying any store file, binary, or cache file.
        {
            let mut cache = TOKSCALE_COLLECT_CACHE
                .lock()
                .unwrap_or_else(PoisonError::into_inner);
            let entry = cache
                .get_mut(&cache_path(&home))
                .expect("cached timeout entry");
            entry.recorded_at = Instant::now()
                .checked_sub(TIMEOUT_RETRY_COOLDOWN + Duration::from_secs(1))
                .expect("expired timeout timestamp");
        }

        let second = collect_with_lookup_trust(&home, env, Duration::ZERO);
        assert_eq!(
            second.status, "observed",
            "expired timeout must retry even when store digest is unchanged: {second:?}"
        );
        assert_eq!(
            TOKSCALE_SPAWN_COUNT.with(std::cell::Cell::get),
            2,
            "expired timeout must respawn tokscale instead of hitting the ordinary cache key check"
        );

        fs::remove_dir_all(root).ok();
    }

    #[test]
    #[cfg(unix)]
    fn tokscale_timeout_with_json_retries_after_cooldown_even_when_store_is_unchanged() {
        use std::os::unix::fs::PermissionsExt;

        let payload = serde_json::to_string(&healthy_models_json()).unwrap();
        let cases = [
            (
                "partial-json",
                payload.clone(),
                "partial",
                "models_timeout_partial",
            ),
            (
                "unrecognized-json",
                r#"{"unexpected":true}"#.to_string(),
                "error",
                "models_unrecognized",
            ),
        ];

        for (label, first_stdout, expected_first_status, expected_first_reason) in cases {
            let root = temp_dir(&format!("tokscale-timeout-{label}"));
            let home = root.join("vc-home");
            let host = root.join("host");
            let projects = host.join(".claude").join("projects");
            fs::create_dir_all(&projects).unwrap();
            fs::write(projects.join("s1.jsonl"), "{}\n").unwrap();

            let flag = root.join("timeout-once");
            fs::write(&flag, "1").unwrap();
            let bin = root.join("timeout-json-then-ok-tokscale");
            let script = format!(
                "#!/bin/sh\nif [ -f '{}' ]; then rm -f '{}'; printf '%s\\n' '{}'; sleep 2; exit 0; fi\nprintf '%s\\n' '{}'\n",
                flag.display(),
                flag.display(),
                first_stdout.replace('\'', "'\\''"),
                payload.replace('\'', "'\\''")
            );
            fs::write(&bin, script).unwrap();
            fs::set_permissions(&bin, fs::Permissions::from_mode(0o700)).unwrap();

            let env = [
                ("HOME", host.to_string_lossy().into_owned()),
                (
                    "VIBECRAFTED_TOKSCALE_HOME",
                    host.to_string_lossy().into_owned(),
                ),
                (
                    "VIBECRAFTED_TOKSCALE_BIN",
                    bin.to_string_lossy().into_owned(),
                ),
                ("VIBECRAFTED_TOKSCALE_TIMEOUT_S", "1".to_string()),
                (
                    "VIBECRAFTED_TOKSCALE_REFRESH_INTERVAL_S",
                    "1800".to_string(),
                ),
            ];

            TOKSCALE_SPAWN_COUNT.with(|c| c.set(0));
            let first = collect_with_lookup_trust(&home, env.clone(), Duration::ZERO);
            assert_eq!(
                first.status, expected_first_status,
                "case={label}: {first:?}"
            );
            assert_eq!(
                first.reason, expected_first_reason,
                "case={label}: {first:?}"
            );
            assert_eq!(
                TOKSCALE_SPAWN_COUNT.with(std::cell::Cell::get),
                1,
                "case={label}"
            );

            // Age past both TIMEOUT_RETRY_COOLDOWN and refresh_cooldown with unchanged inputs.
            {
                let mut cache = TOKSCALE_COLLECT_CACHE
                    .lock()
                    .unwrap_or_else(PoisonError::into_inner);
                let entry = cache
                    .get_mut(&cache_path(&home))
                    .expect("cached timed-out json entry");
                let expired =
                    TIMEOUT_RETRY_COOLDOWN.max(Duration::from_secs(1800)) + Duration::from_secs(1);
                entry.recorded_at = Instant::now()
                    .checked_sub(expired)
                    .expect("expired timestamp");
            }

            let second = collect_with_lookup_trust(&home, env, Duration::ZERO);
            assert_eq!(
                second.status, "observed",
                "case={label}: expired timeout with JSON must retry even when store is unchanged: {second:?}"
            );
            assert_eq!(second.reason, "models_ok", "case={label}: {second:?}");
            assert_eq!(
                TOKSCALE_SPAWN_COUNT.with(std::cell::Cell::get),
                2,
                "case={label}: expired timeout with JSON must respawn tokscale"
            );

            fs::remove_dir_all(root).ok();
        }
    }

    #[test]
    fn tokscale_store_digest_tracks_gemini_cli_home_override() {
        let root = temp_dir("tokscale-gemini-cli-home");
        let host = root.join("host");
        let custom_gemini_home = root.join("custom-gemini-home");
        let custom_chats = custom_gemini_home
            .join(".gemini")
            .join("tmp")
            .join("proj")
            .join("chats");
        let custom_brain = custom_gemini_home
            .join(".gemini")
            .join("antigravity-cli")
            .join("brain")
            .join("conv-junk");
        fs::create_dir_all(&host).unwrap();
        fs::create_dir_all(&custom_chats).unwrap();
        fs::create_dir_all(&custom_brain).unwrap();

        let env_map = BTreeMap::from([
            ("HOME".to_string(), host.to_string_lossy().into_owned()),
            (
                "GEMINI_CLI_HOME".to_string(),
                custom_gemini_home.to_string_lossy().into_owned(),
            ),
        ]);
        let (baseline, _) = tokscale_store_digest(&host, &env_map, Duration::ZERO);

        fs::write(custom_brain.join("ignored.json"), "{}\n").unwrap();
        let (after_brain, _) = tokscale_store_digest(&host, &env_map, Duration::ZERO);
        assert_eq!(
            baseline, after_brain,
            "GEMINI_CLI_HOME digest scope must still ignore antigravity-cli/brain"
        );

        fs::write(custom_chats.join("session-override.json"), "{}\n").unwrap();
        let (after_chat, _) = tokscale_store_digest(&host, &env_map, Duration::ZERO);
        assert_ne!(
            after_brain, after_chat,
            "GEMINI_CLI_HOME override must track .gemini/tmp sessions"
        );

        fs::remove_dir_all(root).ok();
    }

    #[test]
    #[cfg(unix)]
    fn tokscale_timeout_kills_descendant_process_group_and_unblocks_promptly() {
        use std::os::unix::fs::PermissionsExt;

        let root = temp_dir("tokscale-timeout-kills-pgid");
        let home = root.join("vc-home");
        let host = root.join("host");
        let projects = host.join(".claude").join("projects");
        fs::create_dir_all(&projects).unwrap();
        fs::write(projects.join("s1.jsonl"), "{}\n").unwrap();

        let child_pid_file = root.join("grandchild.pid");
        let bin = root.join("wrapper-spawning-descendant");
        let script = format!(
            "#!/bin/sh\nsleep 30 &\nchild_pid=$!\nprintf '%s\\n' \"$child_pid\" > '{}'\nwait \"$child_pid\"\n",
            child_pid_file.display()
        );
        fs::write(&bin, script).unwrap();
        fs::set_permissions(&bin, fs::Permissions::from_mode(0o700)).unwrap();

        let env = [
            ("HOME", host.to_string_lossy().into_owned()),
            (
                "VIBECRAFTED_TOKSCALE_HOME",
                host.to_string_lossy().into_owned(),
            ),
            (
                "VIBECRAFTED_TOKSCALE_BIN",
                bin.to_string_lossy().into_owned(),
            ),
            ("VIBECRAFTED_TOKSCALE_TIMEOUT_S", "1".to_string()),
        ];

        let started = Instant::now();
        let outcome = collect_with_lookup_trust(&home, env, Duration::ZERO);
        let elapsed = started.elapsed();

        let grandchild_pid: Option<u32> = fs::read_to_string(&child_pid_file)
            .ok()
            .and_then(|s| s.trim().parse::<u32>().ok())
            .filter(|&pid| pid > 1);

        // Give the kernel a brief moment to finish tearing down the killed process group.
        let mut grandchild_alive = false;
        if let Some(pid) = grandchild_pid {
            let pid_arg = pid.to_string();
            for _ in 0..20 {
                let alive = Command::new("kill")
                    .args(["-0", &pid_arg])
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .status()
                    .is_ok_and(|s| s.success());
                if !alive {
                    grandchild_alive = false;
                    break;
                }
                grandchild_alive = true;
                std::thread::sleep(Duration::from_millis(25));
            }
            if grandchild_alive {
                // Best-effort cleanup so a failing test never leaks `sleep 30`.
                let _ = Command::new("kill")
                    .args(["-KILL", &pid_arg])
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .status();
            }
        }

        fs::remove_dir_all(root).ok();

        assert_eq!(outcome.reason, "models_timeout", "{outcome:?}");
        assert!(
            grandchild_pid.is_some(),
            "wrapper must have spawned and recorded descendant pid"
        );
        assert!(
            !grandchild_alive,
            "timeout must terminate descendant processes in the tokscale process group (pid={grandchild_pid:?})"
        );
        assert!(
            elapsed < Duration::from_secs(5),
            "timeout must unblock stdout/stderr readers promptly instead of waiting for descendants (elapsed={elapsed:?})"
        );
    }
}
