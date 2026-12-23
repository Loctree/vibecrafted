use std::{
    collections::{HashMap, HashSet},
    path::Path,
};

use crate::{
    LoadedEntry, PricingMap, Result, cli::SharedArgs, debug_log, parse_tz, read_files_parallel,
};

use super::{
    parser::{
        DEFAULT_MODEL, KimiCachedFile, kimi_entry_key, kimi_entry_to_loaded,
        parse_kimi_file as parse_kimi_file_inner, read_wire_file, resolve_entry_model,
    },
    paths::discover_wire_files,
};

pub fn load_entries(shared: &SharedArgs, pricing: &PricingMap) -> Result<Vec<LoadedEntry>> {
    crate::progress::track_usage_load(crate::progress::UsageLoadAgent("Kimi"), shared.json, || {
        load_entries_inner(shared, pricing)
    })
}

fn load_entries_inner(shared: &SharedArgs, pricing: &PricingMap) -> Result<Vec<LoadedEntry>> {
    let tz = parse_tz(shared.timezone.as_deref());
    let files = discover_wire_files()?;
    // Read wire files in parallel, then apply the first-wins dedup sequentially
    // over the original discovery order so the surviving entry per key matches
    // the single-threaded read.
    let loaded = read_files_parallel(&files, shared.single_thread, |file| {
        read_wire_file(file).unwrap_or_else(|error| {
            debug_log(
                shared,
                format!("Failed to read Kimi wire file {}: {error}", file.display()),
            );
            (DEFAULT_MODEL.to_string(), Vec::new())
        })
    });
    let mut entries = Vec::new();
    let mut seen = HashSet::new();
    for (configured_model, file_entries) in loaded {
        for entry in file_entries {
            let resolved_model = resolve_entry_model(&entry, &configured_model).to_string();
            let key = kimi_entry_key(&entry, &resolved_model);
            if seen.insert(key) {
                entries.push(kimi_entry_to_loaded(
                    entry,
                    &resolved_model,
                    tz.as_ref(),
                    shared.mode,
                    pricing,
                ));
            }
        }
    }
    entries.sort_by_key(|entry| entry.timestamp);
    Ok(entries)
}

/// Parses one Kimi file (`wire.jsonl` or `config.json`) into a serializable
/// per-file cache entry without reading sidecars.
pub fn parse_kimi_file(path: &Path) -> Result<KimiCachedFile> {
    parse_kimi_file_inner(path)
}

/// Joins cached Kimi `wire.jsonl` and `config.json` files, deduplicates,
/// prices, and sorts entries identically to [`load_entries`].
pub fn finalize_kimi_files<T: std::borrow::Borrow<KimiCachedFile>>(
    files: &[T],
    shared: &SharedArgs,
    pricing: &PricingMap,
) -> Result<Vec<LoadedEntry>> {
    let tz = parse_tz(shared.timezone.as_deref());
    let mut configs: HashMap<&Path, Option<&str>> = HashMap::new();
    for file in files {
        if let KimiCachedFile::Config(config) = file.borrow() {
            configs.insert(config.root_dir.as_path(), config.model.as_deref());
        }
    }
    let mut entries = Vec::new();
    let mut seen = HashSet::new();
    for file in files {
        let KimiCachedFile::Wire(wire) = file.borrow() else {
            continue;
        };
        let configured_model = wire
            .root_dir
            .as_deref()
            .and_then(|root| configs.get(root).copied().flatten())
            .unwrap_or(DEFAULT_MODEL);
        for entry in &wire.entries {
            let resolved_model = resolve_entry_model(entry, configured_model);
            let key = kimi_entry_key(entry, resolved_model);
            if seen.insert(key) {
                entries.push(kimi_entry_to_loaded(
                    entry.clone(),
                    resolved_model,
                    tz.as_ref(),
                    shared.mode,
                    pricing,
                ));
            }
        }
    }
    entries.sort_by_key(|entry| entry.timestamp);
    Ok(entries)
}

#[cfg(test)]
mod tests {
    use super::super::paths::KIMI_DATA_DIR_ENV;
    use super::*;
    use ccusage_test_support::{EnvVarGuard, fs_fixture};

    #[test]
    fn loads_status_update_token_usage_from_wire_files() {
        let fixture = fs_fixture!({
            "config.json": r#"{"model":"kimi-k2"}"#,
            "sessions/group/session-a/wire.jsonl": [
                r#"{"type":"metadata","protocol_version":"1.3"}"#,
                r#"{"timestamp":1770983426.420942,"message":{"type":"TurnBegin","payload":{"user_input":"hello"}}}"#,
                r#"{"timestamp":1770983427.123,"message":{"type":"StatusUpdate","payload":{"token_usage":{"input_other":100,"output":50,"input_cache_read":10,"input_cache_creation":20},"message_id":"msg-1"}}}"#,
            ]
            .join("\n"),
        });
        let _cleanup = EnvVarGuard::set(KIMI_DATA_DIR_ENV, fixture.root());
        let shared = SharedArgs {
            timezone: Some("UTC".to_string()),
            ..SharedArgs::default()
        };
        let entries = load_entries(&shared, &PricingMap::load_embedded()).unwrap();

        assert_eq!(entries.len(), 1);
        assert_eq!(entries[0].date, "2026-02-13");
        assert_eq!(entries[0].session_id.as_ref(), "session-a");
        assert_eq!(entries[0].model.as_deref(), Some("kimi-k2"));
        assert_eq!(entries[0].data.message.usage.input_tokens, 100);
        assert_eq!(entries[0].data.message.usage.output_tokens, 50);
        assert_eq!(
            entries[0].data.message.usage.cache_creation_input_tokens,
            20
        );
        assert_eq!(entries[0].data.message.usage.cache_read_input_tokens, 10);
    }

    #[test]
    fn loads_kimi_code_usage_record_format() {
        let fixture = fs_fixture!({
            "sessions/workspace/session-b/agents/agent-1/wire.jsonl": [
                r#"{"type":"usage.record","model":"kimi-code/kimi-for-coding","usage":{"inputOther":3064,"output":76,"inputCacheRead":14848,"inputCacheCreation":0},"usageScope":"turn","time":1782113184943}"#,
                r#"{"type":"usage.record","model":"kimi-code/kimi-for-coding","usage":{"inputOther":5000,"output":200,"inputCacheRead":20000,"inputCacheCreation":100},"usageScope":"session","time":1782113185000}"#,
            ]
            .join("\n"),
        });
        let _cleanup = EnvVarGuard::set(KIMI_DATA_DIR_ENV, fixture.root());
        let shared = SharedArgs {
            timezone: Some("UTC".to_string()),
            ..SharedArgs::default()
        };
        let entries = load_entries(&shared, &PricingMap::load_embedded()).unwrap();

        assert_eq!(entries.len(), 1, "session-scoped record must be skipped");
        assert_eq!(entries[0].session_id.as_ref(), "session-b");
        assert_eq!(entries[0].model.as_deref(), Some("kimi-for-coding"));
        assert_eq!(entries[0].data.message.usage.input_tokens, 3064);
        assert_eq!(entries[0].data.message.usage.output_tokens, 76);
        assert_eq!(entries[0].data.message.usage.cache_read_input_tokens, 14848);
        assert_eq!(entries[0].data.message.usage.cache_creation_input_tokens, 0);
    }

    #[test]
    fn skips_malformed_and_zero_token_wire_lines() {
        let fixture = fs_fixture!({
            "sessions/group/session-a/wire.jsonl": [
                "not json",
                r#"{"timestamp":1770983427,"message":{"type":"StatusUpdate","payload":{"token_usage":{"input_other":0,"output":0,"input_cache_read":0,"input_cache_creation":0}}}}"#,
            ]
            .join("\n"),
        });
        let _cleanup = EnvVarGuard::set(KIMI_DATA_DIR_ENV, fixture.root());
        let entries = load_entries(&SharedArgs::default(), &PricingMap::load_embedded()).unwrap();

        assert!(entries.is_empty());
    }

    #[test]
    fn finalize_resolves_old_format_model_from_cached_config_without_reparsing_wire() {
        let fixture = fs_fixture!({
            "config.json": r#"{"model":"kimi-k2.5"}"#,
            "sessions/group/session-old/wire.jsonl": [
                r#"{"timestamp":1770983427.123,"message":{"type":"StatusUpdate","payload":{"token_usage":{"input_other":1000,"output":200,"input_cache_read":100,"input_cache_creation":0},"message_id":"msg-old"}}}"#,
            ]
            .join("\n"),
            "sessions/ws/session-new/agents/agent-1/wire.jsonl": [
                r#"{"type":"usage.record","model":"kimi-code/kimi-k2.5","usage":{"inputOther":500,"output":100,"inputCacheRead":0,"inputCacheCreation":0},"usageScope":"turn","time":1782113184943}"#,
            ]
            .join("\n"),
        });
        let shared = SharedArgs {
            timezone: Some("UTC".to_string()),
            ..SharedArgs::default()
        };
        let pricing = PricingMap::load_embedded();

        // Parse wire files once, then vary only the cached config entry.
        let cached_old =
            parse_kimi_file(&fixture.path("sessions/group/session-old/wire.jsonl")).unwrap();
        let cached_new =
            parse_kimi_file(&fixture.path("sessions/ws/session-new/agents/agent-1/wire.jsonl"))
                .unwrap();
        let cached_cfg_a = parse_kimi_file(&fixture.path("config.json")).unwrap();

        let with_a = finalize_kimi_files(
            &[cached_cfg_a, cached_old.clone(), cached_new.clone()],
            &shared,
            &pricing,
        )
        .unwrap();
        assert_eq!(with_a.len(), 2);
        assert_eq!(with_a[0].model.as_deref(), Some("kimi-k2.5"));
        assert_eq!(with_a[1].model.as_deref(), Some("kimi-k2.5"));
        let cost_a = with_a[0].cost;

        // Change config.json on disk without re-parsing either wire.jsonl.
        std::fs::write(fixture.path("config.json"), r#"{"model":"kimi-k3"}"#).unwrap();
        let cached_cfg_b = parse_kimi_file(&fixture.path("config.json")).unwrap();
        let with_b = finalize_kimi_files(
            &[cached_cfg_b, cached_old.clone(), cached_new.clone()],
            &shared,
            &pricing,
        )
        .unwrap();
        assert_eq!(with_b[0].model.as_deref(), Some("kimi-k3"));
        assert!(
            (with_b[0].cost - cost_a).abs() > f64::EPSILON,
            "pricing must update when config.json switches models"
        );
        assert_eq!(
            with_b[1].model.as_deref(),
            Some("kimi-k2.5"),
            "new-format usage.record must keep its explicit model"
        );

        // Removing config falls back to DEFAULT_MODEL for old format only.
        let without_cfg =
            finalize_kimi_files(&[cached_old, cached_new], &shared, &pricing).unwrap();
        assert_eq!(without_cfg[0].model.as_deref(), Some(DEFAULT_MODEL));
        assert_eq!(without_cfg[1].model.as_deref(), Some("kimi-k2.5"));
    }

    #[test]
    fn finalize_isolates_config_per_kimi_root_dir() {
        let root_a = fs_fixture!({
            "config.json": r#"{"model":"kimi-k2.5"}"#,
            "sessions/group/session-a/wire.jsonl": r#"{"timestamp":1770983427.0,"message":{"type":"StatusUpdate","payload":{"token_usage":{"input_other":100,"output":50,"input_cache_read":0,"input_cache_creation":0},"message_id":"msg-a"}}}"#,
        });
        let root_b = fs_fixture!({
            "config.json": r#"{"model":"kimi-k3"}"#,
            "sessions/group/session-b/wire.jsonl": r#"{"timestamp":1770983428.0,"message":{"type":"StatusUpdate","payload":{"token_usage":{"input_other":100,"output":50,"input_cache_read":0,"input_cache_creation":0},"message_id":"msg-b"}}}"#,
        });
        let joined = format!("{},{}", root_a.root().display(), root_b.root().display());
        let _cleanup = EnvVarGuard::set(KIMI_DATA_DIR_ENV, &joined);

        let shared = SharedArgs {
            timezone: Some("UTC".to_string()),
            ..SharedArgs::default()
        };
        let pricing = PricingMap::load_embedded();
        let discovered = super::super::paths::discover_kimi_files().unwrap();
        let cached: Vec<_> = discovered
            .iter()
            .map(|path| parse_kimi_file(path).unwrap())
            .collect();
        let finalized = finalize_kimi_files(&cached, &shared, &pricing).unwrap();
        let direct = load_entries(&shared, &pricing).unwrap();

        assert_eq!(finalized.len(), 2);
        assert_eq!(finalized[0].session_id.as_ref(), "session-a");
        assert_eq!(finalized[0].model.as_deref(), Some("kimi-k2.5"));
        assert_eq!(finalized[1].session_id.as_ref(), "session-b");
        assert_eq!(finalized[1].model.as_deref(), Some("kimi-k3"));
        assert_eq!(finalized.len(), direct.len());
        for (got, want) in finalized.iter().zip(direct.iter()) {
            assert_eq!(got.session_id, want.session_id);
            assert_eq!(got.model, want.model);
            assert!((got.cost - want.cost).abs() < 1e-12);
        }
    }
}
