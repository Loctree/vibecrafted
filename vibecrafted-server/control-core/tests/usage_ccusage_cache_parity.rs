//! Comprehensive parity, invalidation, WAL, deletion, rotation, and restart
//! tests for the per-file `ccusage` cache across all six providers.

#[path = "support/ccusage_env.rs"]
mod ccusage_env;

use std::collections::{BTreeMap, HashMap};
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, PoisonError};
use std::time::{Duration, SystemTime};

use chrono::{DateTime, Datelike, Days, SecondsFormat, Utc};
use control_core::usage_ccusage::{
    PROJECTION_FILE, ProjectedSession, Provider, collect_provider_full_uncached, collect_with_stats,
};
use control_core::usage_ccusage_cache::{
    CACHE_DIR_NAME, FileStamp, LEGACY_CACHE_FILE_NAME, ProviderCollectStats, SourceStamp,
    clear_in_memory_cache, path_cache_key, shard_file_name, shard_index,
};
use serde_json::{Value, json};

use ccusage_env::{point_provider_stores_at, private_dir};

static ENV_LOCK: Mutex<()> = Mutex::new(());

struct TestRig {
    root: PathBuf,
    store: PathBuf,
    home: PathBuf,
}

impl TestRig {
    fn new(label: &str) -> Self {
        let root = private_dir(label);
        let store = root.join("store");
        let host = root.join("host");
        let home = root.join("home");
        fs::create_dir_all(&store).expect("store");
        fs::create_dir_all(&host).expect("host");
        fs::create_dir_all(&home).expect("home");

        // SAFETY: every test in this binary holds `ENV_LOCK` for its entire
        // duration and runs single-threaded adapters with no background threads.
        // nosemgrep: rust.lang.security.unsafe-usage.unsafe-usage -- serialized under ENV_LOCK in single-threaded integration tests
        unsafe {
            point_provider_stores_at(&store, &host);
            std::env::set_var("ANTIGRAVITY_DATA_DIR", store.join("agy"));
            std::env::remove_var("COPILOT_OTEL_FILE_EXPORTER_PATH");
        }

        Self { root, store, home }
    }
}

impl Drop for TestRig {
    fn drop(&mut self) {
        clear_in_memory_cache(&self.home);
        let _ = fs::remove_dir_all(&self.root);
    }
}

fn days_ago(days: u64) -> DateTime<Utc> {
    Utc::now()
        .checked_sub_days(Days::new(days))
        .expect("date in range")
}

fn rfc3339(at: DateTime<Utc>) -> String {
    at.to_rfc3339_opts(SecondsFormat::Millis, true)
}

fn age_file(path: &Path, secs_ago: u64) {
    let past = SystemTime::now() - Duration::from_secs(secs_ago);
    fs::File::options()
        .write(true)
        .open(path)
        .unwrap_or_else(|err| panic!("open {}: {err}", path.display()))
        .set_modified(past)
        .unwrap_or_else(|err| panic!("set_modified {}: {err}", path.display()));
}

fn append_line(path: &Path, line: &str) {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).expect("parent dir");
    }
    let mut file = fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)
        .expect("open append");
    writeln!(file, "{line}").expect("write line");
}

fn read_projected_sessions(home: &Path, provider: Provider) -> Vec<ProjectedSession> {
    let path = home
        .join("telemetry")
        .join(provider.agent())
        .join(PROJECTION_FILE);
    let raw = fs::read(&path).unwrap_or_else(|err| panic!("read {}: {err}", path.display()));
    let value: Value = serde_json::from_slice(&raw).expect("projection json");
    serde_json::from_value(value["sessions"].clone()).expect("projected sessions")
}

fn stat_for(stats: &[ProviderCollectStats], provider: Provider) -> &ProviderCollectStats {
    stats
        .iter()
        .find(|item| item.provider == provider.agent())
        .unwrap_or_else(|| panic!("missing stats for {}", provider.agent()))
}

#[derive(serde::Serialize)]
struct ExpectedProjection<'a> {
    schema: &'static str,
    sessions: &'a [ProjectedSession],
}

fn assert_exact_parity(home: &Path, provider: Provider, context: &str) {
    let path = home
        .join("telemetry")
        .join(provider.agent())
        .join(PROJECTION_FILE);
    let cached_raw = fs::read(&path).unwrap_or_else(|err| panic!("read {}: {err}", path.display()));
    let full = collect_provider_full_uncached(provider)
        .unwrap_or_else(|err| panic!("{context} ({}) full failed: {err}", provider.agent()));
    let expected_raw = serde_json::to_vec(&ExpectedProjection {
        schema: "vibecrafted.ccusage-sessions.v1",
        sessions: &full,
    })
    .expect("encode expected projection json");
    if cached_raw != expected_raw {
        let cached = read_projected_sessions(home, provider);
        panic!(
            "{context}: incremental projection diverged from full uncached for {}\ncached_json: {}\nexpected_json: {}\ncached_sessions: {cached:?}\nfull_sessions: {full:?}",
            provider.agent(),
            String::from_utf8_lossy(&cached_raw),
            String::from_utf8_lossy(&expected_raw),
        );
    }
}

// ---------------------------------------------------------------------------
// Synthetic fixture builders for all 6 providers
// ---------------------------------------------------------------------------

fn claude_path(store: &Path, session: &str) -> PathBuf {
    store
        .join("claude/projects/-fixture-project")
        .join(format!("{session}.jsonl"))
}

fn claude_line(
    session: &str,
    msg_id: &str,
    req_id: &str,
    at: DateTime<Utc>,
    model: &str,
    usage: [u64; 4],
) -> String {
    let [input, cache_read, cache_write, output] = usage;
    json!({
        "cwd": "/fixture/project",
        "isSidechain": false,
        "message": {
            "content": [],
            "id": msg_id,
            "model": model,
            "role": "assistant",
            "type": "message",
            "usage": {
                "cache_creation_input_tokens": cache_write,
                "cache_read_input_tokens": cache_read,
                "input_tokens": input,
                "output_tokens": output,
            },
        },
        "requestId": req_id,
        "sessionId": session,
        "timestamp": rfc3339(at),
        "type": "assistant",
        "uuid": format!("{session}-{msg_id}"),
        "version": "2.1.316",
    })
    .to_string()
}

fn codex_session_path(store: &Path, session: &str, at: DateTime<Utc>, compressed: bool) -> PathBuf {
    let ext = if compressed { "jsonl.zst" } else { "jsonl" };
    store
        .join("codex/sessions")
        .join(format!("{:04}", at.year()))
        .join(format!("{:02}", at.month()))
        .join(format!("{:02}", at.day()))
        .join(format!(
            "rollout-{}-{session}.{ext}",
            at.format("%Y-%m-%dT%H-%M-%S")
        ))
}

fn codex_meta_lines(
    session: &str,
    forked_from: Option<&str>,
    at: DateTime<Utc>,
    model: &str,
) -> Vec<String> {
    let mut payload = json!({
        "cli_version": "0.162.1",
        "cwd": "/fixture/project",
        "id": session,
        "model_provider": "openai",
        "originator": "codex-tui",
        "source": "cli",
        "timestamp": rfc3339(at),
    });
    if let Some(parent) = forked_from {
        payload["forked_from_id"] = json!(parent);
    }
    vec![
        json!({
            "payload": payload,
            "timestamp": rfc3339(at),
            "type": "session_meta",
        })
        .to_string(),
        json!({
            "payload": {"cwd": "/fixture/project", "model": model, "turn_id": "t"},
            "timestamp": rfc3339(at),
            "type": "turn_context",
        })
        .to_string(),
    ]
}

fn codex_token_line(at: DateTime<Utc>, last: [u64; 3], total: [u64; 3]) -> String {
    let block = |[input, cached, output]: [u64; 3]| {
        json!({
            "cache_write_input_tokens": 0,
            "cached_input_tokens": cached,
            "input_tokens": input,
            "output_tokens": output,
            "reasoning_output_tokens": 0,
            "total_tokens": input + output,
        })
    };
    json!({
        "payload": {
            "info": {
                "last_token_usage": block(last),
                "model_context_window": 475_000,
                "total_token_usage": block(total),
            },
            "type": "token_count",
        },
        "timestamp": rfc3339(at),
        "type": "event_msg",
    })
    .to_string()
}

fn grok_session_dir(store: &Path, session: &str) -> PathBuf {
    store
        .join("grok/sessions/%2Ffixture%2Fproject")
        .join(session)
}

fn grok_turn_line(
    session_id: &str,
    prompt_id: &str,
    model: &str,
    at_unix_secs: i64,
    usage: [u64; 4],
) -> String {
    let [input, cached, output, cost_ticks] = usage;
    json!({
        "method": "_x.ai/session/update",
        "params": {
            "sessionId": session_id,
            "update": {
                "prompt_id": prompt_id,
                "sessionUpdate": "turn_completed",
                "stop_reason": "end_turn",
                "usage": {
                    "apiDurationMs": 1200,
                    "cacheCreationTokens": 0,
                    "cachedReadTokens": cached,
                    "costUsdTicks": cost_ticks,
                    "inputTokens": input,
                    "modelCalls": 1,
                    "modelUsage": {
                        model: {
                            "apiDurationMs": 1200,
                            "cacheCreationTokens": 0,
                            "cachedReadTokens": cached,
                            "costUsdTicks": cost_ticks,
                            "inputTokens": input,
                            "modelCalls": 1,
                            "outputTokens": output,
                            "reasoningTokens": 0,
                            "totalTokens": input + output,
                        }
                    },
                    "numTurns": 1,
                    "outputTokens": output,
                    "reasoningTokens": 0,
                    "totalTokens": input + output,
                }
            }
        },
        "timestamp": at_unix_secs,
    })
    .to_string()
}

fn kimi_wire_path(store: &Path, session: &str) -> PathBuf {
    store
        .join("kimi/sessions/wd_fixture")
        .join(session)
        .join("agents/main/wire.jsonl")
}

fn kimi_turn_line(at_millis: i64, input: u64, cache_read: u64, output: u64) -> String {
    json!({
        "model": "kimi-code/k3",
        "time": at_millis,
        "type": "usage.record",
        "usage": {
            "inputCacheCreation": 0,
            "inputCacheRead": cache_read,
            "inputOther": input,
            "output": output,
        },
        "usageScope": "turn",
    })
    .to_string()
}

fn copilot_events_path(store: &Path, session: &str) -> PathBuf {
    store
        .join("copilot/session-state")
        .join(session)
        .join("events.jsonl")
}

fn write_copilot_session(
    path: &Path,
    session: &str,
    at: DateTime<Utc>,
    input: u64,
    cache_read: u64,
    output: u64,
) {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).expect("copilot dir");
    }
    let start = json!({
        "data": {
            "copilotVersion": "1.0.102",
            "producer": "copilot-agent",
            "selectedModel": "auto",
            "sessionId": session,
            "startTime": rfc3339(at),
            "version": 1,
        },
        "id": format!("start-{session}"),
        "parentId": null,
        "timestamp": rfc3339(at),
        "type": "session.start",
    });
    let shutdown = json!({
        "data": {
            "currentModel": "gpt-6.1-sol",
            "modelMetrics": {
                "gpt-6.1-sol": {
                    "requests": {"cost": 1, "count": 2},
                    "tokenDetails": {
                        "cache_read": {"tokenCount": cache_read},
                        "cache_write": {"tokenCount": 0},
                        "input": {"tokenCount": input},
                        "output": {"tokenCount": output},
                    },
                    "totalNanoAiu": 1_000_000_000_u64,
                    "usage": {
                        "cacheReadTokens": cache_read,
                        "cacheWriteTokens": 0,
                        "inputTokens": input + cache_read,
                        "outputTokens": output,
                        "reasoningTokens": 0,
                    }
                }
            },
            "shutdownType": "routine",
            "totalNanoAiu": 1_000_000_000_u64,
            "totalPremiumRequests": 1,
        },
        "id": format!("stop-{session}"),
        "parentId": format!("start-{session}"),
        "timestamp": rfc3339(at + chrono::Duration::seconds(10)),
        "type": "session.shutdown",
    });
    let content = format!("{start}\n{shutdown}\n");
    fs::write(path, content).expect("write copilot");
}

// Minimal protobuf encoder matching Antigravity's `gen_metadata.data` schema.
fn encode_varint(mut value: u64, out: &mut Vec<u8>) {
    while value >= 0x80 {
        out.push((value as u8 & 0x7f) | 0x80);
        value >>= 7;
    }
    out.push(value as u8);
}

fn proto_varint(field: u64, value: u64, out: &mut Vec<u8>) {
    encode_varint(field << 3, out);
    encode_varint(value, out);
}

fn proto_bytes(field: u64, value: &[u8], out: &mut Vec<u8>) {
    encode_varint((field << 3) | 2, out);
    encode_varint(value.len() as u64, out);
    out.extend_from_slice(value);
}

fn agy_metadata_blob(
    model: &str,
    response_id: &str,
    ts_secs: u64,
    input: u64,
    cache_read: u64,
    output: u64,
) -> Vec<u8> {
    let mut usage = Vec::new();
    proto_varint(2, input, &mut usage);
    proto_varint(3, output, &mut usage);
    if cache_read > 0 {
        proto_varint(5, cache_read, &mut usage);
    }
    proto_varint(10, output, &mut usage);
    proto_bytes(11, response_id.as_bytes(), &mut usage);

    let mut ts = Vec::new();
    proto_varint(1, ts_secs, &mut ts);
    let mut gen_info = Vec::new();
    proto_bytes(4, &ts, &mut gen_info);

    let mut chat_model = Vec::new();
    proto_bytes(4, &usage, &mut chat_model);
    proto_bytes(9, &gen_info, &mut chat_model);
    proto_bytes(19, model.as_bytes(), &mut chat_model);

    let mut metadata = Vec::new();
    proto_bytes(1, &chat_model, &mut metadata);
    metadata
}

fn init_agy_db(path: &Path, wal_mode: bool) -> sqlite::Connection {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).expect("agy dir");
    }
    let conn = sqlite::open(path).expect("open sqlite");
    if wal_mode {
        conn.execute("PRAGMA journal_mode=WAL;").expect("wal");
        conn.execute("PRAGMA wal_autocheckpoint=0;")
            .expect("no autocheckpoint");
    }
    conn.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB NOT NULL);")
        .expect("create gen_metadata");
    conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, metadata BLOB);")
        .expect("create steps");
    conn.execute("CREATE TABLE trajectory_metadata_blob (data BLOB);")
        .expect("create trajectory_metadata_blob");
    conn
}

fn insert_agy_row(conn: &sqlite::Connection, idx: i64, blob: &[u8]) {
    let mut stmt = conn
        .prepare("INSERT INTO gen_metadata (idx, data) VALUES (?1, ?2)")
        .expect("prepare");
    stmt.bind((1, idx)).expect("bind idx");
    stmt.bind((2, blob)).expect("bind blob");
    stmt.next().expect("insert");
}

fn sidecar_path(path: &Path, suffix: &str) -> PathBuf {
    let mut os = path.as_os_str().to_os_string();
    os.push(suffix);
    PathBuf::from(os)
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

#[test]
fn cold_warm_and_restart_match_full_uncached_across_all_six_providers() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("all-six-parity");
    let old = days_ago(6);
    let recent_past = days_ago(2);

    // 1. Claude: 2 files with a cross-file duplicate (message.id + requestId).
    let claude_a = claude_path(&rig.store, "c1a0de00-0000-4000-8000-000000000201");
    let claude_b = claude_path(&rig.store, "c1a0de00-0000-4000-8000-000000000202");
    append_line(
        &claude_a,
        &claude_line(
            "c1a0de00-0000-4000-8000-000000000201",
            "msg_shared_1",
            "req_shared_1",
            old,
            "claude-opus-5-5",
            [100, 200, 30, 40],
        ),
    );
    append_line(
        &claude_b,
        &claude_line(
            "c1a0de00-0000-4000-8000-000000000202",
            "msg_shared_1",
            "req_shared_1",
            old,
            "claude-opus-5-5",
            [100, 200, 30, 40],
        ),
    );
    append_line(
        &claude_b,
        &claude_line(
            "c1a0de00-0000-4000-8000-000000000202",
            "msg_unique_2",
            "req_unique_2",
            recent_past,
            "claude-sonnet-5-5",
            [50, 10, 5, 25],
        ),
    );
    age_file(&claude_a, 60);
    age_file(&claude_b, 60);

    // 2. Codex: parent .jsonl + forked child .jsonl (replays parent turn) + .jsonl.zst.
    let parent_id = "01a0de00-0000-7000-8000-000000000201";
    let fork_id = "01a0de00-0000-7000-8000-000000000202";
    let zst_id = "01a0de00-0000-7000-8000-000000000203";
    let codex_parent = codex_session_path(&rig.store, parent_id, old, false);
    for line in codex_meta_lines(parent_id, None, old, "gpt-6.1-sol") {
        append_line(&codex_parent, &line);
    }
    append_line(
        &codex_parent,
        &codex_token_line(
            old + chrono::Duration::seconds(5),
            [1000, 200, 50],
            [1000, 200, 50],
        ),
    );
    age_file(&codex_parent, 60);

    let fork_at = old + chrono::Duration::seconds(30);
    let codex_fork = codex_session_path(&rig.store, fork_id, fork_at, false);
    for line in codex_meta_lines(fork_id, Some(parent_id), fork_at, "gpt-6.1-sol") {
        append_line(&codex_fork, &line);
    }
    // Replayed parent turn + fork's own turn.
    append_line(
        &codex_fork,
        &codex_token_line(
            old + chrono::Duration::seconds(5),
            [1000, 200, 50],
            [1000, 200, 50],
        ),
    );
    append_line(
        &codex_fork,
        &codex_token_line(
            fork_at + chrono::Duration::seconds(10),
            [400, 50, 20],
            [1400, 250, 70],
        ),
    );
    age_file(&codex_fork, 60);

    let codex_zst = codex_session_path(&rig.store, zst_id, recent_past, true);
    if let Some(parent) = codex_zst.parent() {
        fs::create_dir_all(parent).expect("codex zst dir");
    }
    let mut zst_lines = codex_meta_lines(zst_id, None, recent_past, "gpt-6.1-sol");
    zst_lines.push(codex_token_line(
        recent_past + chrono::Duration::seconds(5),
        [600, 100, 30],
        [600, 100, 30],
    ));
    let zst_payload = format!("{}\n", zst_lines.join("\n"));
    let compressed = zstd::stream::encode_all(zst_payload.as_bytes(), 3).expect("zstd");
    fs::write(&codex_zst, compressed).expect("write zst");
    age_file(&codex_zst, 60);

    // 3. Grok: updates.jsonl + sibling summary.json.
    let grok_dir = grok_session_dir(&rig.store, "01a0de00-0000-7000-8000-000000000204");
    fs::create_dir_all(&grok_dir).expect("grok dir");
    let grok_updates = grok_dir.join("updates.jsonl");
    let grok_summary = grok_dir.join("summary.json");
    append_line(
        &grok_updates,
        &grok_turn_line(
            "01a0de00-0000-7000-8000-000000000204",
            "prompt-1",
            "grok-4.7-build-fast",
            old.timestamp(),
            [5000, 2000, 300, 1_000_000],
        ),
    );
    fs::write(
        &grok_summary,
        json!({
            "info": {"id": "01a0de00-0000-7000-8000-000000000204", "cwd": "/fixture/project"},
            "current_model_id": "grok-4.7-build-fast",
        })
        .to_string(),
    )
    .expect("write grok summary");
    age_file(&grok_updates, 60);
    age_file(&grok_summary, 60);

    // 4. Kimi: wire.jsonl.
    let kimi_file = kimi_wire_path(&rig.store, "session_01a0de00-0000-4000-8000-000000000205");
    append_line(
        &kimi_file,
        &kimi_turn_line(old.timestamp_millis(), 1200, 400, 80),
    );
    age_file(&kimi_file, 60);

    // 5. Copilot: session-state/<id>/events.jsonl.
    let copilot_file = copilot_events_path(&rig.store, "01a0de00-0000-4000-8000-000000000206");
    write_copilot_session(
        &copilot_file,
        "01a0de00-0000-4000-8000-000000000206",
        old,
        300,
        1500,
        90,
    );
    age_file(&copilot_file, 60);

    // 6. Antigravity: one WAL DB (open writer keeping WAL active) + one quiescent DB.
    let agy_wal_db = rig.store.join("agy/conversations/agy-wal-session.db");
    let agy_quiet_db = rig.store.join("agy/conversations/agy-quiet-session.db");
    let wal_conn = init_agy_db(&agy_wal_db, true);
    insert_agy_row(
        &wal_conn,
        1,
        &agy_metadata_blob("gemini-3-pro", "resp-wal-1", 1_778_000_000, 400, 100, 60),
    );
    let quiet_conn = init_agy_db(&agy_quiet_db, false);
    insert_agy_row(
        &quiet_conn,
        1,
        &agy_metadata_blob("gemini-3-pro", "resp-quiet-1", 1_778_000_100, 250, 50, 35),
    );
    drop(quiet_conn);
    age_file(&agy_wal_db, 60);
    let agy_wal_sidecar = sidecar_path(&agy_wal_db, "-wal");
    assert!(agy_wal_sidecar.is_file(), "WAL sidecar should exist");
    age_file(&agy_wal_sidecar, 60);
    age_file(&agy_quiet_db, 60);

    // Cold collect: every provider parses all discovered files and matches full.
    let cold = collect_with_stats(&rig.home);
    for provider in Provider::ALL {
        let row = cold
            .rows
            .iter()
            .find(|r| r.agent == provider.agent())
            .expect("provider row");
        assert_eq!(row.status, "ok", "{row:?}");
        let stat = stat_for(&cold.stats, provider);
        assert!(stat.files_discovered > 0, "{stat:?}");
        assert_eq!(stat.files_parsed, stat.files_discovered, "{stat:?}");
        assert_eq!(stat.files_cache_hit, 0, "{stat:?}");
        assert_eq!(stat.files_volatile, 0, "{stat:?}");
        assert!(stat.cache_written, "{stat:?}");
        assert!(stat.sessions_written, "{stat:?}");
        let shard_dir = rig
            .home
            .join("telemetry")
            .join(provider.agent())
            .join(CACHE_DIR_NAME);
        assert!(
            shard_dir.is_dir(),
            "expected shard dir {}",
            shard_dir.display()
        );
        assert!(stat.shards_written > 0, "{stat:?}");
        assert!(stat.cache_bytes_written > 0, "{stat:?}");
        let shard_files: usize = fs::read_dir(&shard_dir)
            .expect("read shard dir")
            .filter_map(Result::ok)
            .filter(|entry| {
                entry
                    .file_name()
                    .to_str()
                    .is_some_and(|name| name.starts_with("shard-") && name.ends_with(".zst"))
            })
            .count();
        assert_eq!(shard_files, stat.shards_written, "{stat:?}");
        assert_exact_parity(&rig.home, provider, "cold");
    }
    assert!(
        !sidecar_path(&agy_quiet_db, "-shm").exists(),
        "opening quiescent Antigravity DB must not create -shm"
    );

    // Warm collects #1 and #2: zero parses, zero logical bytes read, zero disk writes.
    for run in ["warm-1", "warm-2"] {
        let warm = collect_with_stats(&rig.home);
        for provider in Provider::ALL {
            let stat = stat_for(&warm.stats, provider);
            assert_eq!(stat.files_parsed, 0, "{run}: {stat:?}");
            assert_eq!(
                stat.files_cache_hit, stat.files_discovered,
                "{run}: {stat:?}"
            );
            assert_eq!(stat.logical_bytes_read, 0, "{run}: {stat:?}");
            assert!(!stat.sessions_written, "{run}: {stat:?}");
            assert!(!stat.cache_written, "{run}: {stat:?}");
            assert_exact_parity(&rig.home, provider, run);
        }
    }

    // Simulated process restart: drop in-memory cache, reload compressed disk cache.
    clear_in_memory_cache(&rig.home);
    let restarted = collect_with_stats(&rig.home);
    for provider in Provider::ALL {
        let stat = stat_for(&restarted.stats, provider);
        assert_eq!(stat.files_parsed, 0, "restart: {stat:?}");
        assert_eq!(
            stat.files_cache_hit, stat.files_discovered,
            "restart: {stat:?}"
        );
        assert_eq!(stat.logical_bytes_read, 0, "restart: {stat:?}");
        assert!(!stat.cache_written, "restart: {stat:?}");
        assert!(!stat.sessions_written, "restart: {stat:?}");
        assert_exact_parity(&rig.home, provider, "restart");
    }

    drop(wal_conn);
}

#[test]
fn antigravity_wal_insert_without_checkpoint_re_parses_only_wal_db() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("agy-wal");

    let db_wal = rig.store.join("agy/conversations/active-wal.db");
    let db_quiet = rig.store.join("agy/conversations/quiet.db");
    let wal_conn = init_agy_db(&db_wal, true);
    insert_agy_row(
        &wal_conn,
        1,
        &agy_metadata_blob("gemini-3-pro", "wal-row-1", 1_778_000_000, 100, 20, 30),
    );
    let quiet_conn = init_agy_db(&db_quiet, false);
    insert_agy_row(
        &quiet_conn,
        1,
        &agy_metadata_blob("gemini-3-pro", "quiet-row-1", 1_778_000_050, 50, 10, 15),
    );
    drop(quiet_conn);

    let wal_sidecar = sidecar_path(&db_wal, "-wal");
    age_file(&db_wal, 60);
    age_file(&wal_sidecar, 60);
    age_file(&db_quiet, 60);

    let cold = collect_with_stats(&rig.home);
    let agy_cold = stat_for(&cold.stats, Provider::Agy);
    assert_eq!(agy_cold.files_discovered, 2);
    assert_eq!(agy_cold.files_parsed, 2);
    assert!(!sidecar_path(&db_quiet, "-shm").exists());
    assert_exact_parity(&rig.home, Provider::Agy, "agy cold");

    let main_db_stamp_before = FileStamp::capture(&db_wal).expect("main db stamp");

    // Insert row 2 into WAL with autocheckpoint disabled: main .db stays untouched.
    insert_agy_row(
        &wal_conn,
        2,
        &agy_metadata_blob("gemini-3-pro", "wal-row-2", 1_778_000_200, 700, 80, 90),
    );
    age_file(&wal_sidecar, 60);
    let main_db_stamp_after = FileStamp::capture(&db_wal).expect("main db stamp after");
    assert_eq!(
        main_db_stamp_before, main_db_stamp_after,
        "main .db file must remain untouched without checkpoint"
    );

    let after_insert = collect_with_stats(&rig.home);
    let agy_after = stat_for(&after_insert.stats, Provider::Agy);
    assert_eq!(agy_after.files_discovered, 2, "{agy_after:?}");
    assert_eq!(agy_after.files_cache_hit, 1, "{agy_after:?}");
    assert_eq!(agy_after.files_parsed, 1, "{agy_after:?}");
    assert!(agy_after.sessions_written, "{agy_after:?}");
    assert!(agy_after.cache_written, "{agy_after:?}");
    assert!(!sidecar_path(&db_quiet, "-shm").exists());
    assert_exact_parity(&rig.home, Provider::Agy, "agy after wal insert");

    let sessions = read_projected_sessions(&rig.home, Provider::Agy);
    let active = sessions
        .iter()
        .find(|s| s.id == "active-wal")
        .expect("active-wal session");
    assert_eq!(active.input, 800);
    assert_eq!(active.output, 120);

    drop(wal_conn);
}

#[test]
fn single_file_append_re_parses_only_one_file_per_provider() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("single-append");
    let old = days_ago(5);
    let newer = days_ago(1);

    // Claude: 2 files.
    let claude_1 = claude_path(&rig.store, "c1a0de00-0000-4000-8000-000000000301");
    let claude_2 = claude_path(&rig.store, "c1a0de00-0000-4000-8000-000000000302");
    append_line(
        &claude_1,
        &claude_line(
            "c1a0de00-0000-4000-8000-000000000301",
            "m1",
            "r1",
            old,
            "claude-opus-5-5",
            [10, 20, 30, 40],
        ),
    );
    append_line(
        &claude_2,
        &claude_line(
            "c1a0de00-0000-4000-8000-000000000302",
            "m2",
            "r2",
            old,
            "claude-opus-5-5",
            [50, 60, 70, 80],
        ),
    );
    age_file(&claude_1, 60);
    age_file(&claude_2, 60);

    // Codex: 2 files.
    let codex_id_1 = "01a0de00-0000-7000-8000-000000000301";
    let codex_id_2 = "01a0de00-0000-7000-8000-000000000302";
    let codex_1 = codex_session_path(&rig.store, codex_id_1, old, false);
    let codex_2 = codex_session_path(&rig.store, codex_id_2, newer, false);
    for (path, id, at) in [(&codex_1, codex_id_1, old), (&codex_2, codex_id_2, newer)] {
        for line in codex_meta_lines(id, None, at, "gpt-6.1-sol") {
            append_line(path, &line);
        }
        append_line(
            path,
            &codex_token_line(
                at + chrono::Duration::seconds(5),
                [500, 100, 25],
                [500, 100, 25],
            ),
        );
        age_file(path, 60);
    }

    // Grok: 2 sessions (each with updates.jsonl).
    let grok_1 =
        grok_session_dir(&rig.store, "01a0de00-0000-7000-8000-000000000303").join("updates.jsonl");
    let grok_2 =
        grok_session_dir(&rig.store, "01a0de00-0000-7000-8000-000000000304").join("updates.jsonl");
    append_line(
        &grok_1,
        &grok_turn_line(
            "01a0de00-0000-7000-8000-000000000303",
            "p1",
            "grok-4.7-build-fast",
            old.timestamp(),
            [1000, 200, 50, 100_000],
        ),
    );
    append_line(
        &grok_2,
        &grok_turn_line(
            "01a0de00-0000-7000-8000-000000000304",
            "p2",
            "grok-4.7-build-fast",
            old.timestamp(),
            [2000, 300, 60, 200_000],
        ),
    );
    age_file(&grok_1, 60);
    age_file(&grok_2, 60);

    // Kimi: 2 sessions.
    let kimi_1 = kimi_wire_path(&rig.store, "session_01a0de00-0000-4000-8000-000000000305");
    let kimi_2 = kimi_wire_path(&rig.store, "session_01a0de00-0000-4000-8000-000000000306");
    append_line(
        &kimi_1,
        &kimi_turn_line(old.timestamp_millis(), 100, 20, 10),
    );
    append_line(
        &kimi_2,
        &kimi_turn_line(old.timestamp_millis(), 200, 40, 20),
    );
    age_file(&kimi_1, 60);
    age_file(&kimi_2, 60);

    // Copilot: 2 sessions.
    let copilot_1 = copilot_events_path(&rig.store, "01a0de00-0000-4000-8000-000000000307");
    let copilot_2 = copilot_events_path(&rig.store, "01a0de00-0000-4000-8000-000000000308");
    write_copilot_session(
        &copilot_1,
        "01a0de00-0000-4000-8000-000000000307",
        old,
        100,
        500,
        30,
    );
    write_copilot_session(
        &copilot_2,
        "01a0de00-0000-4000-8000-000000000308",
        old,
        200,
        600,
        40,
    );
    age_file(&copilot_1, 60);
    age_file(&copilot_2, 60);

    let _cold = collect_with_stats(&rig.home);

    // Append/update 1 file in each provider.
    append_line(
        &claude_1,
        &claude_line(
            "c1a0de00-0000-4000-8000-000000000301",
            "m3",
            "r3",
            newer,
            "claude-opus-5-5",
            [111, 222, 333, 444],
        ),
    );
    age_file(&claude_1, 60);

    append_line(
        &codex_1,
        &codex_token_line(
            newer + chrono::Duration::seconds(5),
            [300, 50, 15],
            [800, 150, 40],
        ),
    );
    age_file(&codex_1, 60);

    append_line(
        &grok_1,
        &grok_turn_line(
            "01a0de00-0000-7000-8000-000000000303",
            "p3",
            "grok-4.7-build-fast",
            newer.timestamp(),
            [3000, 400, 70, 300_000],
        ),
    );
    age_file(&grok_1, 60);

    append_line(
        &kimi_1,
        &kimi_turn_line(newer.timestamp_millis(), 500, 80, 40),
    );
    age_file(&kimi_1, 60);

    write_copilot_session(
        &copilot_1,
        "01a0de00-0000-4000-8000-000000000307",
        newer,
        450,
        900,
        75,
    );
    age_file(&copilot_1, 60);

    let delta = collect_with_stats(&rig.home);
    for provider in [
        Provider::Claude,
        Provider::Codex,
        Provider::Grok,
        Provider::Kimi,
        Provider::Copilot,
    ] {
        let stat = stat_for(&delta.stats, provider);
        assert_eq!(stat.files_discovered, 2, "{stat:?}");
        assert_eq!(stat.files_cache_hit, 1, "{stat:?}");
        assert_eq!(stat.files_parsed, 1, "{stat:?}");
        assert!(stat.sessions_written, "{stat:?}");
        assert!(stat.cache_written, "{stat:?}");
        assert_exact_parity(&rig.home, provider, "single-file append");
    }
}

#[test]
fn volatile_recent_file_is_not_frozen_in_cache_until_aged() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("volatile");
    let file = claude_path(&rig.store, "c1a0de00-0000-4000-8000-000000000401");
    append_line(
        &file,
        &claude_line(
            "c1a0de00-0000-4000-8000-000000000401",
            "m1",
            "r1",
            Utc::now(),
            "claude-opus-5-5",
            [100, 200, 300, 400],
        ),
    );
    // Deliberately leave mtime == now (within 2s grace window).

    let run1 = collect_with_stats(&rig.home);
    let stat1 = stat_for(&run1.stats, Provider::Claude);
    assert_eq!(stat1.files_parsed, 1, "{stat1:?}");
    assert_eq!(stat1.files_volatile, 1, "{stat1:?}");
    assert!(!stat1.cache_written, "volatile entry must not be persisted");
    assert!(stat1.sessions_written, "{stat1:?}");
    assert_exact_parity(&rig.home, Provider::Claude, "volatile run1");

    // Second immediate run still re-reads the volatile file, yet skips writing unchanged sessions.
    let run2 = collect_with_stats(&rig.home);
    let stat2 = stat_for(&run2.stats, Provider::Claude);
    assert_eq!(stat2.files_parsed, 1, "{stat2:?}");
    assert_eq!(stat2.files_volatile, 1, "{stat2:?}");
    assert!(!stat2.cache_written, "{stat2:?}");
    assert!(!stat2.sessions_written, "{stat2:?}");

    // Once the file ages past the grace window, it settles into the cache.
    age_file(&file, 60);
    let run3 = collect_with_stats(&rig.home);
    let stat3 = stat_for(&run3.stats, Provider::Claude);
    assert_eq!(stat3.files_parsed, 1, "{stat3:?}");
    assert_eq!(stat3.files_volatile, 0, "{stat3:?}");
    assert!(stat3.cache_written, "{stat3:?}");
    assert!(!stat3.sessions_written, "{stat3:?}");

    let run4 = collect_with_stats(&rig.home);
    let stat4 = stat_for(&run4.stats, Provider::Claude);
    assert_eq!(stat4.files_cache_hit, 1, "{stat4:?}");
    assert_eq!(stat4.files_parsed, 0, "{stat4:?}");
    assert_eq!(stat4.logical_bytes_read, 0, "{stat4:?}");
    assert!(!stat4.cache_written, "{stat4:?}");
    assert!(!stat4.sessions_written, "{stat4:?}");
}

#[test]
fn deleting_old_session_file_prunes_cache_and_projection() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("delete-old");
    let ten_days_ago = days_ago(10);
    let yesterday = days_ago(1);

    let claude_old = claude_path(&rig.store, "c1a0de00-0000-4000-8000-000000000501");
    let claude_keep = claude_path(&rig.store, "c1a0de00-0000-4000-8000-000000000502");
    append_line(
        &claude_old,
        &claude_line(
            "c1a0de00-0000-4000-8000-000000000501",
            "m-old",
            "r-old",
            ten_days_ago,
            "claude-opus-5-5",
            [500, 100, 0, 50],
        ),
    );
    append_line(
        &claude_keep,
        &claude_line(
            "c1a0de00-0000-4000-8000-000000000502",
            "m-keep",
            "r-keep",
            yesterday,
            "claude-opus-5-5",
            [20, 30, 0, 10],
        ),
    );
    age_file(&claude_old, 10 * 86_400);
    age_file(&claude_keep, 60);

    let _cold = collect_with_stats(&rig.home);
    assert_eq!(
        read_projected_sessions(&rig.home, Provider::Claude).len(),
        2
    );

    fs::remove_file(&claude_old).expect("delete old session");
    let after = collect_with_stats(&rig.home);
    let stat = stat_for(&after.stats, Provider::Claude);
    assert_eq!(stat.files_discovered, 1, "{stat:?}");
    assert_eq!(stat.files_cache_hit, 1, "{stat:?}");
    assert_eq!(stat.files_parsed, 0, "{stat:?}");
    assert_eq!(stat.files_removed, 1, "{stat:?}");
    assert!(stat.cache_written, "{stat:?}");
    assert!(stat.sessions_written, "{stat:?}");

    let remaining = read_projected_sessions(&rig.home, Provider::Claude);
    assert_eq!(remaining.len(), 1);
    assert_eq!(remaining[0].id, "c1a0de00-0000-4000-8000-000000000502");
    assert_exact_parity(&rig.home, Provider::Claude, "after deleting old file");
}

#[test]
fn rotation_same_length_overwrite_rename_and_codex_zst_swap_stay_in_sync() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("rotation");
    let old = days_ago(4);

    // 1. Same-length overwrite on Claude (exact same byte count, old mtime restored).
    let claude_file = claude_path(&rig.store, "c1a0de00-0000-4000-8000-000000000601");
    let before_line = claude_line(
        "c1a0de00-0000-4000-8000-000000000601",
        "m1",
        "r1",
        old,
        "claude-opus-5-5",
        [1000, 2000, 3000, 4000],
    );
    let after_line = claude_line(
        "c1a0de00-0000-4000-8000-000000000601",
        "m1",
        "r1",
        old,
        "claude-opus-5-5",
        [5000, 2000, 3000, 4000],
    );
    assert_eq!(before_line.len(), after_line.len(), "equal-length payload");
    let fixed_mtime = SystemTime::now() - Duration::from_secs(600);
    fs::create_dir_all(claude_file.parent().expect("dir")).expect("dir");
    fs::write(&claude_file, format!("{before_line}\n")).expect("write before");
    fs::File::options()
        .write(true)
        .open(&claude_file)
        .expect("open")
        .set_modified(fixed_mtime)
        .expect("set fixed mtime");

    // 2. Atomic rename replacement on Kimi.
    let kimi_file = kimi_wire_path(&rig.store, "session_01a0de00-0000-4000-8000-000000000602");
    append_line(
        &kimi_file,
        &kimi_turn_line(old.timestamp_millis(), 100, 50, 20),
    );
    age_file(&kimi_file, 600);

    // 3. Codex .jsonl -> .jsonl.zst -> .jsonl rotation.
    let codex_id = "01a0de00-0000-7000-8000-000000000603";
    let codex_plain = codex_session_path(&rig.store, codex_id, old, false);
    let codex_zst = codex_session_path(&rig.store, codex_id, old, true);
    let mut codex_lines = codex_meta_lines(codex_id, None, old, "gpt-6.1-sol");
    codex_lines.push(codex_token_line(
        old + chrono::Duration::seconds(5),
        [500, 100, 20],
        [500, 100, 20],
    ));
    fs::create_dir_all(codex_plain.parent().expect("codex dir")).expect("codex dir");
    fs::write(&codex_plain, format!("{}\n", codex_lines.join("\n"))).expect("write plain");
    age_file(&codex_plain, 600);

    let _cold = collect_with_stats(&rig.home);

    // Pause briefly so POSIX ctime advances on the same-length overwrite.
    std::thread::sleep(Duration::from_millis(20));

    // Overwrite Claude with exact same length and exact same mtime (only ctime changes on Unix).
    fs::write(&claude_file, format!("{after_line}\n")).expect("write same-length");
    fs::File::options()
        .write(true)
        .open(&claude_file)
        .expect("open")
        .set_modified(fixed_mtime)
        .expect("restore fixed mtime");

    // Replace Kimi via atomic rename (new inode).
    let kimi_tmp = kimi_file.with_extension("jsonl.new");
    fs::write(
        &kimi_tmp,
        format!("{}\n", kimi_turn_line(old.timestamp_millis(), 900, 50, 20)),
    )
    .expect("write tmp");
    age_file(&kimi_tmp, 600);
    fs::rename(&kimi_tmp, &kimi_file).expect("atomic rename");

    // Rotate Codex from .jsonl to .jsonl.zst with an extra turn.
    codex_lines.push(codex_token_line(
        old + chrono::Duration::seconds(15),
        [200, 50, 10],
        [700, 150, 30],
    ));
    let compressed =
        zstd::stream::encode_all(format!("{}\n", codex_lines.join("\n")).as_bytes(), 3)
            .expect("zstd");
    fs::write(&codex_zst, compressed).expect("write zst");
    age_file(&codex_zst, 600);
    fs::remove_file(&codex_plain).expect("remove plain");

    let rotated = collect_with_stats(&rig.home);
    let claude_stat = stat_for(&rotated.stats, Provider::Claude);
    assert_eq!(claude_stat.files_parsed, 1, "{claude_stat:?}");
    assert_exact_parity(&rig.home, Provider::Claude, "same-length overwrite");
    assert_eq!(
        read_projected_sessions(&rig.home, Provider::Claude)[0].input,
        5000
    );

    let kimi_stat = stat_for(&rotated.stats, Provider::Kimi);
    assert_eq!(kimi_stat.files_parsed, 1, "{kimi_stat:?}");
    assert_exact_parity(&rig.home, Provider::Kimi, "atomic rename");
    assert_eq!(
        read_projected_sessions(&rig.home, Provider::Kimi)[0].input,
        900
    );

    let codex_stat = stat_for(&rotated.stats, Provider::Codex);
    assert_eq!(codex_stat.files_parsed, 1, "{codex_stat:?}");
    assert_eq!(codex_stat.files_removed, 1, "{codex_stat:?}");
    assert_exact_parity(&rig.home, Provider::Codex, "jsonl -> jsonl.zst");

    // Rotate Codex back from .jsonl.zst to .jsonl.
    fs::write(&codex_plain, format!("{}\n", codex_lines.join("\n"))).expect("restore plain");
    age_file(&codex_plain, 600);
    fs::remove_file(&codex_zst).expect("remove zst");

    let restored = collect_with_stats(&rig.home);
    let codex_restored = stat_for(&restored.stats, Provider::Codex);
    assert_eq!(codex_restored.files_parsed, 1, "{codex_restored:?}");
    assert_eq!(codex_restored.files_removed, 1, "{codex_restored:?}");
    assert_exact_parity(&rig.home, Provider::Codex, "jsonl.zst -> jsonl");
}

#[test]
fn sharded_cache_writes_only_mutated_shard_gc_removes_empty_shard_and_restart_hits_all() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("sharded-gc-restart");
    let old = days_ago(6);
    let newer = days_ago(1);

    let mut files = Vec::new();
    let mut bucket_counts: HashMap<u8, usize> = HashMap::new();
    for idx in 0..24_usize {
        let session = format!("c1a0de00-0000-4000-8000-000000007{:03}", idx);
        let path = claude_path(&rig.store, &session);
        append_line(
            &path,
            &claude_line(
                &session,
                &format!("m-{idx}"),
                &format!("r-{idx}"),
                old,
                "claude-opus-5-5",
                [100 + idx as u64, 200, 30, 40],
            ),
        );
        age_file(&path, 60);
        let bucket = shard_index(&path_cache_key(&path));
        *bucket_counts.entry(bucket).or_default() += 1;
        files.push((session, path, bucket));
    }

    // Plant a legacy v1 monolithic cache file and verify v2 save cleans it up.
    let claude_telemetry = rig.home.join("telemetry/claude");
    fs::create_dir_all(&claude_telemetry).expect("telemetry dir");
    let legacy_path = claude_telemetry.join(LEGACY_CACHE_FILE_NAME);
    fs::write(&legacy_path, b"legacy-v1-bytes").expect("write legacy");

    let cold = collect_with_stats(&rig.home);
    let cold_stat = stat_for(&cold.stats, Provider::Claude);
    assert_eq!(cold_stat.files_discovered, 24);
    assert_eq!(cold_stat.files_parsed, 24);
    assert_eq!(cold_stat.shards_written, bucket_counts.len());
    assert!(
        !legacy_path.exists(),
        "legacy v1 cache file should be removed"
    );
    assert_exact_parity(&rig.home, Provider::Claude, "sharded cold");

    let shard_dir = claude_telemetry.join(CACHE_DIR_NAME);
    let mut stamps_before: BTreeMap<u8, FileStamp> = BTreeMap::new();
    for &bucket in bucket_counts.keys() {
        let path = shard_dir.join(shard_file_name(bucket));
        assert!(path.is_file(), "missing shard {}", path.display());
        stamps_before.insert(bucket, FileStamp::capture(&path).expect("shard stamp"));
    }

    // Pick a file whose bucket has count == 1 for later GC deletion, and a different file to mutate.
    let sole_pos = files
        .iter()
        .position(|(_, _, bucket)| bucket_counts[bucket] == 1)
        .expect("at least one singleton shard among 24 files in 128 buckets");
    let mutate_pos = files
        .iter()
        .position(|(_, _, bucket)| *bucket != files[sole_pos].2)
        .expect("a file in a different shard");

    std::thread::sleep(Duration::from_millis(20));
    let (mutate_session, mutate_path, mutate_bucket) = &files[mutate_pos];
    append_line(
        mutate_path,
        &claude_line(
            mutate_session,
            "m-delta",
            "r-delta",
            newer,
            "claude-opus-5-5",
            [777, 111, 22, 33],
        ),
    );
    age_file(mutate_path, 60);

    let after_mutate = collect_with_stats(&rig.home);
    let mutate_stat = stat_for(&after_mutate.stats, Provider::Claude);
    assert_eq!(mutate_stat.files_parsed, 1, "{mutate_stat:?}");
    assert_eq!(mutate_stat.files_cache_hit, 23, "{mutate_stat:?}");
    assert_eq!(mutate_stat.shards_written, 1, "{mutate_stat:?}");
    assert_eq!(mutate_stat.shards_removed, 0, "{mutate_stat:?}");
    assert!(mutate_stat.cache_bytes_written > 0, "{mutate_stat:?}");
    assert_exact_parity(&rig.home, Provider::Claude, "sharded single mutate");

    for (&bucket, old_stamp) in &stamps_before {
        let path = shard_dir.join(shard_file_name(bucket));
        let now_stamp = FileStamp::capture(&path).expect("shard stamp after mutate");
        if bucket == *mutate_bucket {
            assert_ne!(now_stamp, *old_stamp, "mutated shard must be rewritten");
        } else {
            assert_eq!(
                now_stamp, *old_stamp,
                "untouched shard {bucket:02x} must not be rewritten"
            );
        }
    }

    // Delete the sole file in its shard: GC must remove that shard file from disk.
    let (_, sole_path, sole_bucket) = &files[sole_pos];
    let sole_shard_file = shard_dir.join(shard_file_name(*sole_bucket));
    assert!(sole_shard_file.is_file());
    fs::remove_file(sole_path).expect("remove sole file");

    let after_gc = collect_with_stats(&rig.home);
    let gc_stat = stat_for(&after_gc.stats, Provider::Claude);
    assert_eq!(gc_stat.files_discovered, 23, "{gc_stat:?}");
    assert_eq!(gc_stat.files_cache_hit, 23, "{gc_stat:?}");
    assert_eq!(gc_stat.files_parsed, 0, "{gc_stat:?}");
    assert_eq!(gc_stat.files_removed, 1, "{gc_stat:?}");
    assert_eq!(gc_stat.shards_written, 0, "{gc_stat:?}");
    assert_eq!(gc_stat.shards_removed, 1, "{gc_stat:?}");
    assert!(gc_stat.cache_written, "{gc_stat:?}");
    assert!(
        !sole_shard_file.exists(),
        "emptied shard file must be deleted by GC"
    );
    assert_exact_parity(&rig.home, Provider::Claude, "sharded gc empty shard");

    // Restart process: reload v2 shards from disk and get 100% cache hits with exact parity.
    clear_in_memory_cache(&rig.home);
    let after_restart = collect_with_stats(&rig.home);
    let restart_stat = stat_for(&after_restart.stats, Provider::Claude);
    assert_eq!(restart_stat.files_discovered, 23, "{restart_stat:?}");
    assert_eq!(restart_stat.files_cache_hit, 23, "{restart_stat:?}");
    assert_eq!(restart_stat.files_parsed, 0, "{restart_stat:?}");
    assert_eq!(restart_stat.shards_written, 0, "{restart_stat:?}");
    assert!(!restart_stat.cache_written, "{restart_stat:?}");
    assert!(!restart_stat.sessions_written, "{restart_stat:?}");
    assert_exact_parity(&rig.home, Provider::Claude, "sharded restart");
}

#[test]
fn volatile_transition_on_previously_cached_file_skips_shard_write_until_settled() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("cached-volatile-settled");
    let old = days_ago(4);

    let session_a = "c1a0de00-0000-4000-8000-000000008001";
    let session_b = "c1a0de00-0000-4000-8000-000000008002";
    let file_a = claude_path(&rig.store, session_a);
    let file_b = claude_path(&rig.store, session_b);

    append_line(
        &file_a,
        &claude_line(
            session_a,
            "m-a1",
            "r-a1",
            old,
            "claude-opus-5-5",
            [100, 50, 10, 20],
        ),
    );
    append_line(
        &file_b,
        &claude_line(
            session_b,
            "m-b1",
            "r-b1",
            old,
            "claude-opus-5-5",
            [300, 60, 15, 25],
        ),
    );
    age_file(&file_a, 60);
    age_file(&file_b, 60);

    let cold = collect_with_stats(&rig.home);
    let cold_stat = stat_for(&cold.stats, Provider::Claude);
    assert_eq!(cold_stat.files_parsed, 2);
    assert!(cold_stat.shards_written >= 1);
    assert_exact_parity(&rig.home, Provider::Claude, "volatile-test cold");

    let shard_a = rig
        .home
        .join("telemetry/claude")
        .join(CACHE_DIR_NAME)
        .join(shard_file_name(shard_index(&path_cache_key(&file_a))));
    let shard_stamp_before = FileStamp::capture(&shard_a).expect("shard stamp before volatile");

    // Append to previously cached `file_a` with mtime == NOW (< 2s volatile window).
    std::thread::sleep(Duration::from_millis(20));
    append_line(
        &file_a,
        &claude_line(
            session_a,
            "m-a2",
            "r-a2",
            Utc::now(),
            "claude-opus-5-5",
            [500, 100, 0, 80],
        ),
    );

    let vol = collect_with_stats(&rig.home);
    let vol_stat = stat_for(&vol.stats, Provider::Claude);
    assert_eq!(vol_stat.files_discovered, 2, "{vol_stat:?}");
    assert_eq!(vol_stat.files_cache_hit, 1, "{vol_stat:?}");
    assert_eq!(vol_stat.files_parsed, 1, "{vol_stat:?}");
    assert_eq!(vol_stat.files_volatile, 1, "{vol_stat:?}");
    assert!(
        !vol_stat.cache_written,
        "volatile transition on cached file must NOT write cache shards: {vol_stat:?}"
    );
    assert_eq!(vol_stat.shards_written, 0, "{vol_stat:?}");
    assert_eq!(vol_stat.shards_removed, 0, "{vol_stat:?}");
    assert_eq!(vol_stat.cache_bytes_written, 0, "{vol_stat:?}");
    assert!(
        vol_stat.sessions_written,
        "projection must reflect fresh volatile tokens: {vol_stat:?}"
    );
    assert_eq!(
        FileStamp::capture(&shard_a).expect("shard stamp during volatile"),
        shard_stamp_before,
        "on-disk shard must remain untouched during volatile cycle"
    );
    assert_exact_parity(&rig.home, Provider::Claude, "cached -> volatile");

    // Once `file_a` settles past the 2s window, exactly 1 shard is persisted.
    age_file(&file_a, 60);
    let settled = collect_with_stats(&rig.home);
    let settled_stat = stat_for(&settled.stats, Provider::Claude);
    assert_eq!(settled_stat.files_discovered, 2, "{settled_stat:?}");
    assert_eq!(settled_stat.files_cache_hit, 1, "{settled_stat:?}");
    assert_eq!(settled_stat.files_parsed, 1, "{settled_stat:?}");
    assert_eq!(settled_stat.files_volatile, 0, "{settled_stat:?}");
    assert!(settled_stat.cache_written, "{settled_stat:?}");
    assert_eq!(settled_stat.shards_written, 1, "{settled_stat:?}");
    assert!(settled_stat.cache_bytes_written > 0, "{settled_stat:?}");
    assert!(
        !settled_stat.sessions_written,
        "projection bytes already matched the volatile cycle: {settled_stat:?}"
    );
    assert_ne!(
        FileStamp::capture(&shard_a).expect("shard stamp after settle"),
        shard_stamp_before,
        "on-disk shard must be updated once settled"
    );
    assert_exact_parity(&rig.home, Provider::Claude, "volatile -> settled");

    // Subsequent idle cycle short-circuits cleanly with zero reads and zero writes.
    let idle = collect_with_stats(&rig.home);
    let idle_stat = stat_for(&idle.stats, Provider::Claude);
    assert_eq!(idle_stat.files_cache_hit, 2, "{idle_stat:?}");
    assert_eq!(idle_stat.files_parsed, 0, "{idle_stat:?}");
    assert_eq!(idle_stat.logical_bytes_read, 0, "{idle_stat:?}");
    assert!(!idle_stat.cache_written, "{idle_stat:?}");
    assert!(!idle_stat.sessions_written, "{idle_stat:?}");
    assert_exact_parity(&rig.home, Provider::Claude, "post-settled idle");
}
