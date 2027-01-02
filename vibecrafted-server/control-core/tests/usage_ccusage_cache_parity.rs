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
    clear_in_memory_cache, in_memory_stamp_count, path_cache_key, shard_file_name, shard_index,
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
        Self::new_with_kimi_roots(label, &[])
    }

    fn new_with_kimi_roots(label: &str, kimi_subdirs: &[&str]) -> Self {
        let root = private_dir(label);
        let store = root.join("store");
        let host = root.join("host");
        let home = root.join("home");
        fs::create_dir_all(&store).expect("store");
        fs::create_dir_all(&host).expect("host");
        fs::create_dir_all(&home).expect("home");
        let joined_kimi = if kimi_subdirs.is_empty() {
            None
        } else {
            let mut dirs = Vec::with_capacity(kimi_subdirs.len());
            for sub in kimi_subdirs {
                let dir = store.join(sub);
                fs::create_dir_all(&dir).expect("kimi subdir");
                dirs.push(dir.display().to_string());
            }
            Some(dirs.join(","))
        };

        // SAFETY: every test in this binary holds `ENV_LOCK` for its entire
        // duration and runs single-threaded adapters with no background threads.
        // nosemgrep: rust.lang.security.unsafe-usage.unsafe-usage -- serialized under ENV_LOCK in single-threaded integration tests
        unsafe {
            point_provider_stores_at(&store, &host);
            if let Some(ref kimi_dirs) = joined_kimi {
                std::env::set_var("KIMI_DATA_DIR", kimi_dirs);
            }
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

fn kimi_old_wire_path(store: &Path, session: &str) -> PathBuf {
    store
        .join("kimi/sessions/group_fixture")
        .join(session)
        .join("wire.jsonl")
}

fn kimi_old_status_line(
    at_secs: f64,
    message_id: &str,
    input: u64,
    cache_read: u64,
    output: u64,
) -> String {
    json!({
        "timestamp": at_secs,
        "message": {
            "type": "StatusUpdate",
            "payload": {
                "token_usage": {
                    "input_other": input,
                    "output": output,
                    "input_cache_read": cache_read,
                    "input_cache_creation": 0,
                },
                "message_id": message_id,
            }
        }
    })
    .to_string()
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

#[test]
fn kimi_config_changes_invalidate_cached_old_format_model_and_pricing() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("kimi-config-invalidation");
    let old = days_ago(5);

    let config_file = rig.store.join("kimi/config.json");
    let old_session_id = "session_old_config_001";
    let new_session_id = "session_new_explicit_002";
    let old_wire = kimi_old_wire_path(&rig.store, old_session_id);
    let new_wire = kimi_wire_path(&rig.store, new_session_id);

    fs::create_dir_all(config_file.parent().expect("kimi root")).expect("kimi root");
    fs::write(&config_file, r#"{"model":"kimi-k2.5"}"#).expect("write config A");
    append_line(
        &old_wire,
        &kimi_old_status_line(old.timestamp() as f64, "msg-old-1", 10_000, 2_000, 1_000),
    );
    append_line(
        &new_wire,
        &json!({
            "model": "kimi-code/kimi-k2.5",
            "time": old.timestamp_millis(),
            "type": "usage.record",
            "usage": {
                "inputCacheCreation": 0,
                "inputCacheRead": 500,
                "inputOther": 2_000,
                "output": 400,
            },
            "usageScope": "turn",
        })
        .to_string(),
    );
    age_file(&config_file, 60);
    age_file(&old_wire, 60);
    age_file(&new_wire, 60);

    let old_wire_stamp = FileStamp::capture(&old_wire).expect("old wire stamp");
    let new_wire_stamp = FileStamp::capture(&new_wire).expect("new wire stamp");

    let find_session = |sessions: &[ProjectedSession], suffix: &str| -> ProjectedSession {
        sessions
            .iter()
            .find(|session| session.id.ends_with(suffix))
            .cloned()
            .unwrap_or_else(|| panic!("missing kimi session ending with {suffix}: {sessions:?}"))
    };

    // 1. Cold collection caches both wire.jsonl files and config.json (model A = kimi-k2.5).
    let cold = collect_with_stats(&rig.home);
    let cold_stat = stat_for(&cold.stats, Provider::Kimi);
    assert_eq!(cold_stat.files_discovered, 3, "{cold_stat:?}");
    assert_eq!(cold_stat.files_parsed, 3, "{cold_stat:?}");
    assert!(cold_stat.cache_written, "{cold_stat:?}");
    assert_exact_parity(&rig.home, Provider::Kimi, "kimi cold model A");

    let sessions_a = read_projected_sessions(&rig.home, Provider::Kimi);
    let old_a = find_session(&sessions_a, old_session_id);
    let new_a = find_session(&sessions_a, new_session_id);
    assert_eq!(old_a.model, "kimi-k2.5");
    assert_eq!(new_a.model, "kimi-k2.5");
    let cost_a = old_a.cost_amount.expect("kimi-k2.5 cost");
    let new_cost_a = new_a.cost_amount.expect("new format cost");

    // 2. Edit config.json to model B (kimi-k3) in the same process while wire.jsonl is untouched.
    std::thread::sleep(Duration::from_millis(20));
    fs::write(&config_file, r#"{"model":"kimi-k3"}"#).expect("write config B");
    age_file(&config_file, 60);
    assert_eq!(
        FileStamp::capture(&old_wire).expect("old wire stamp unchanged"),
        old_wire_stamp
    );
    assert_eq!(
        FileStamp::capture(&new_wire).expect("new wire stamp unchanged"),
        new_wire_stamp
    );

    let warm_b = collect_with_stats(&rig.home);
    let warm_b_stat = stat_for(&warm_b.stats, Provider::Kimi);
    assert_eq!(warm_b_stat.files_discovered, 3, "{warm_b_stat:?}");
    assert_eq!(
        warm_b_stat.files_cache_hit, 2,
        "unchanged wire.jsonl files must stay cache hits: {warm_b_stat:?}"
    );
    assert_eq!(
        warm_b_stat.files_parsed, 1,
        "only config.json should be re-parsed: {warm_b_stat:?}"
    );
    assert_exact_parity(&rig.home, Provider::Kimi, "kimi warm config A -> B");

    let sessions_b = read_projected_sessions(&rig.home, Provider::Kimi);
    let old_b = find_session(&sessions_b, old_session_id);
    let new_b = find_session(&sessions_b, new_session_id);
    assert_eq!(old_b.model, "kimi-k3");
    let cost_b = old_b.cost_amount.expect("kimi-k3 cost");
    assert!(
        cost_b > cost_a,
        "kimi-k3 cost ({cost_b}) must exceed kimi-k2.5 cost ({cost_a})"
    );
    assert_eq!(
        new_b.model, "kimi-k2.5",
        "new-format session must retain its explicit model"
    );
    assert_eq!(new_b.cost_amount, Some(new_cost_a));

    // 3. Edit config.json to model C (kimi-k2.6) and reload persisted shards after a restart.
    std::thread::sleep(Duration::from_millis(20));
    fs::write(&config_file, r#"{"model":"kimi-k2.6"}"#).expect("write config C");
    age_file(&config_file, 60);
    clear_in_memory_cache(&rig.home);
    assert_eq!(
        FileStamp::capture(&old_wire).expect("old wire stamp after restart"),
        old_wire_stamp
    );

    let restart_c = collect_with_stats(&rig.home);
    let restart_c_stat = stat_for(&restart_c.stats, Provider::Kimi);
    assert_eq!(restart_c_stat.files_discovered, 3, "{restart_c_stat:?}");
    assert_eq!(restart_c_stat.files_cache_hit, 2, "{restart_c_stat:?}");
    assert_eq!(restart_c_stat.files_parsed, 1, "{restart_c_stat:?}");
    assert_exact_parity(&rig.home, Provider::Kimi, "kimi restart config B -> C");

    let sessions_c = read_projected_sessions(&rig.home, Provider::Kimi);
    let old_c = find_session(&sessions_c, old_session_id);
    assert_eq!(old_c.model, "kimi-k2.6");
    let cost_c = old_c.cost_amount.expect("kimi-k2.6 cost");
    assert!(
        cost_c > cost_a && cost_c < cost_b,
        "kimi-k2.6 cost ({cost_c}) must sit between kimi-k2.5 ({cost_a}) and kimi-k3 ({cost_b})"
    );

    // 4. Remove config.json (fallback to default kimi-for-coding) with untouched wire.jsonl.
    fs::remove_file(&config_file).expect("remove config");
    assert_eq!(
        FileStamp::capture(&old_wire).expect("old wire stamp after removal"),
        old_wire_stamp
    );

    let removed = collect_with_stats(&rig.home);
    let removed_stat = stat_for(&removed.stats, Provider::Kimi);
    assert_eq!(removed_stat.files_discovered, 2, "{removed_stat:?}");
    assert_eq!(removed_stat.files_cache_hit, 2, "{removed_stat:?}");
    assert_eq!(removed_stat.files_parsed, 0, "{removed_stat:?}");
    assert_eq!(removed_stat.files_removed, 1, "{removed_stat:?}");
    assert_exact_parity(&rig.home, Provider::Kimi, "kimi config removed -> default");

    let sessions_default = read_projected_sessions(&rig.home, Provider::Kimi);
    let old_default = find_session(&sessions_default, old_session_id);
    assert_eq!(old_default.model, "kimi-for-coding");

    // Verify the removal persists across a restart.
    clear_in_memory_cache(&rig.home);
    let removed_restart = collect_with_stats(&rig.home);
    let removed_restart_stat = stat_for(&removed_restart.stats, Provider::Kimi);
    assert_eq!(
        removed_restart_stat.files_cache_hit, 2,
        "{removed_restart_stat:?}"
    );
    assert_eq!(
        removed_restart_stat.files_parsed, 0,
        "{removed_restart_stat:?}"
    );
    assert_exact_parity(
        &rig.home,
        Provider::Kimi,
        "kimi config removed after restart",
    );

    // 5. Re-add config.json as a fresh volatile file (< 2s window): projection updates
    //    immediately without writing shards, then persists once settled.
    fs::write(&config_file, r#"{"model":"kimi-k3"}"#).expect("re-add config volatile");
    let added_vol = collect_with_stats(&rig.home);
    let added_vol_stat = stat_for(&added_vol.stats, Provider::Kimi);
    assert_eq!(added_vol_stat.files_discovered, 3, "{added_vol_stat:?}");
    assert_eq!(added_vol_stat.files_cache_hit, 2, "{added_vol_stat:?}");
    assert_eq!(added_vol_stat.files_parsed, 1, "{added_vol_stat:?}");
    assert_eq!(added_vol_stat.files_volatile, 1, "{added_vol_stat:?}");
    assert!(!added_vol_stat.cache_written, "{added_vol_stat:?}");
    assert_exact_parity(&rig.home, Provider::Kimi, "kimi config re-added volatile");

    let sessions_vol = read_projected_sessions(&rig.home, Provider::Kimi);
    assert_eq!(find_session(&sessions_vol, old_session_id).model, "kimi-k3");

    age_file(&config_file, 60);
    let settled = collect_with_stats(&rig.home);
    let settled_stat = stat_for(&settled.stats, Provider::Kimi);
    assert_eq!(settled_stat.files_cache_hit, 2, "{settled_stat:?}");
    assert_eq!(settled_stat.files_parsed, 1, "{settled_stat:?}");
    assert_eq!(settled_stat.files_volatile, 0, "{settled_stat:?}");
    assert!(settled_stat.cache_written, "{settled_stat:?}");
    assert_exact_parity(&rig.home, Provider::Kimi, "kimi config re-added settled");

    clear_in_memory_cache(&rig.home);
    let final_restart = collect_with_stats(&rig.home);
    let final_restart_stat = stat_for(&final_restart.stats, Provider::Kimi);
    assert_eq!(
        final_restart_stat.files_cache_hit, 3,
        "{final_restart_stat:?}"
    );
    assert_eq!(final_restart_stat.files_parsed, 0, "{final_restart_stat:?}");
    assert_exact_parity(
        &rig.home,
        Provider::Kimi,
        "kimi config settled after restart",
    );
    assert_eq!(
        find_session(
            &read_projected_sessions(&rig.home, Provider::Kimi),
            old_session_id
        )
        .model,
        "kimi-k3"
    );
}

#[test]
fn kimi_config_isolated_per_data_dir_and_malformed_config_falls_back_to_default() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new_with_kimi_roots(
        "kimi-multi-root-config",
        &["kimi-a", "kimi-b", "kimi-empty"],
    );
    let old = days_ago(6);

    let root_a = rig.store.join("kimi-a");
    let root_b = rig.store.join("kimi-b");
    let root_empty = rig.store.join("kimi-empty");

    let cfg_a = root_a.join("config.json");
    let cfg_b = root_b.join("config.json");
    let cfg_empty = root_empty.join("config.json");
    fs::write(&cfg_a, r#"{"model":"kimi-k2.5"}"#).expect("cfg_a");
    fs::write(&cfg_b, r#"{"model":"kimi-k3"}"#).expect("cfg_b");
    fs::write(&cfg_empty, r#"{"model":"kimi-k2.6"}"#).expect("cfg_empty");

    let wire_a = root_a.join("sessions/g/session_root_a/wire.jsonl");
    let wire_b = root_b.join("sessions/g/session_root_b/wire.jsonl");
    append_line(
        &wire_a,
        &kimi_old_status_line(old.timestamp() as f64, "msg-a", 1_000, 0, 200),
    );
    append_line(
        &wire_b,
        &kimi_old_status_line(old.timestamp() as f64 + 1.0, "msg-b", 1_000, 0, 200),
    );
    for file in [&cfg_a, &cfg_b, &cfg_empty, &wire_a, &wire_b] {
        age_file(file, 60);
    }

    let cold = collect_with_stats(&rig.home);
    let cold_stat = stat_for(&cold.stats, Provider::Kimi);
    // root_empty has no wire.jsonl so its config.json is not discovered or cached.
    assert_eq!(cold_stat.files_discovered, 4, "{cold_stat:?}");
    assert_exact_parity(&rig.home, Provider::Kimi, "kimi multi-root cold");

    let sessions = read_projected_sessions(&rig.home, Provider::Kimi);
    let sess_a = sessions
        .iter()
        .find(|s| s.id.ends_with("session_root_a"))
        .expect("session_root_a");
    let sess_b = sessions
        .iter()
        .find(|s| s.id.ends_with("session_root_b"))
        .expect("session_root_b");
    assert_eq!(sess_a.model, "kimi-k2.5");
    assert_eq!(sess_b.model, "kimi-k3");

    // Corrupt root_b/config.json: only root_b falls back to default, root_a stays kimi-k2.5.
    std::thread::sleep(Duration::from_millis(20));
    fs::write(&cfg_b, "{not valid json").expect("corrupt cfg_b");
    age_file(&cfg_b, 60);

    let after_corrupt = collect_with_stats(&rig.home);
    let corrupt_stat = stat_for(&after_corrupt.stats, Provider::Kimi);
    assert_eq!(corrupt_stat.files_cache_hit, 3, "{corrupt_stat:?}");
    assert_eq!(corrupt_stat.files_parsed, 1, "{corrupt_stat:?}");
    assert_exact_parity(&rig.home, Provider::Kimi, "kimi malformed config fallback");

    let sessions_after = read_projected_sessions(&rig.home, Provider::Kimi);
    assert_eq!(
        sessions_after
            .iter()
            .find(|s| s.id.ends_with("session_root_a"))
            .expect("session_root_a")
            .model,
        "kimi-k2.5"
    );
    assert_eq!(
        sessions_after
            .iter()
            .find(|s| s.id.ends_with("session_root_b"))
            .expect("session_root_b")
            .model,
        "kimi-for-coding"
    );
}

#[test]
fn kimi_legacy_parser_v1_shard_rebuilds_cleanly_without_invalidating_other_providers() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("kimi-parser-v1-upgrade");
    let old = days_ago(5);

    // Seed Claude (parser_version = 1) and Kimi (old format + config.json).
    let claude_session = "c1a0de00-0000-4000-8000-000000009001";
    let claude_file = claude_path(&rig.store, claude_session);
    append_line(
        &claude_file,
        &claude_line(
            claude_session,
            "m-9001",
            "r-9001",
            old,
            "claude-opus-5-5",
            [200, 40, 0, 10],
        ),
    );
    age_file(&claude_file, 60);

    let kimi_cfg = rig.store.join("kimi/config.json");
    let kimi_wire = kimi_old_wire_path(&rig.store, "session_v1_upgrade");
    fs::create_dir_all(kimi_cfg.parent().expect("kimi dir")).expect("kimi dir");
    fs::write(&kimi_cfg, r#"{"model":"kimi-k3"}"#).expect("write kimi config");
    append_line(
        &kimi_wire,
        &kimi_old_status_line(old.timestamp() as f64, "msg-v1", 5_000, 0, 500),
    );
    age_file(&kimi_cfg, 60);
    age_file(&kimi_wire, 60);

    let _cold = collect_with_stats(&rig.home);

    // Overwrite Kimi shard directory with a legacy parser_version=1 envelope carrying stale model.
    let kimi_shard_dir = rig.home.join("telemetry/kimi").join(CACHE_DIR_NAME);
    fs::remove_dir_all(&kimi_shard_dir).expect("clear kimi shards");
    fs::create_dir_all(&kimi_shard_dir).expect("recreate kimi shard dir");
    let wire_key = path_cache_key(&kimi_wire);
    let wire_stamp = FileStamp::capture(&kimi_wire).expect("wire stamp");
    let legacy_envelope = json!({
        "schema_version": 2,
        "parser_version": 1,
        "entries": {
            wire_key.clone(): {
                "stamp": wire_stamp,
                "value": {
                    "entries": [{
                        "timestamp": old.timestamp_millis(),
                        "timestamp_text": rfc3339(old),
                        "session_id": "session_v1_upgrade",
                        "model": "kimi-k2.5",
                        "message_id": "msg-v1",
                        "input_tokens": 5_000,
                        "output_tokens": 500,
                        "cache_creation_tokens": 0,
                        "cache_read_tokens": 0,
                        "extra_total_tokens": 0
                    }]
                }
            }
        }
    });
    let encoded = zstd::stream::encode_all(
        serde_json::to_vec(&legacy_envelope)
            .expect("serialize legacy")
            .as_slice(),
        3,
    )
    .expect("compress legacy");
    fs::write(
        kimi_shard_dir.join(shard_file_name(shard_index(&wire_key))),
        encoded,
    )
    .expect("write legacy kimi shard");

    clear_in_memory_cache(&rig.home);
    let upgraded = collect_with_stats(&rig.home);

    // Claude stays a warm disk-cache hit (parser_version = 1 unaffected).
    let claude_stat = stat_for(&upgraded.stats, Provider::Claude);
    assert_eq!(claude_stat.files_cache_hit, 1, "{claude_stat:?}");
    assert_eq!(claude_stat.files_parsed, 0, "{claude_stat:?}");

    // Kimi rejects the parser_version=1 shard, re-parses wire + config, and resolves kimi-k3.
    let kimi_stat = stat_for(&upgraded.stats, Provider::Kimi);
    assert_eq!(kimi_stat.files_discovered, 2, "{kimi_stat:?}");
    assert_eq!(kimi_stat.files_parsed, 2, "{kimi_stat:?}");
    assert!(kimi_stat.cache_written, "{kimi_stat:?}");
    assert_exact_parity(&rig.home, Provider::Kimi, "kimi legacy v1 shard upgrade");
    assert_eq!(
        read_projected_sessions(&rig.home, Provider::Kimi)[0].model,
        "kimi-k3"
    );
}

#[test]
#[cfg(unix)]
fn antigravity_ctime_only_metadata_change_does_not_reparse_or_rewrite_shards() {
    use std::os::unix::fs::PermissionsExt;

    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("agy-ctime-only-storm");

    let agy_wal_db = rig.store.join("agy/conversations/agy-ctime-session.db");
    let conn = init_agy_db(&agy_wal_db, true);
    insert_agy_row(
        &conn,
        1,
        &agy_metadata_blob("gemini-3-pro", "resp-ctime-1", 1_778_000_000, 400, 100, 60),
    );
    let wal_sidecar = sidecar_path(&agy_wal_db, "-wal");
    assert!(wal_sidecar.is_file(), "WAL sidecar should exist");
    age_file(&agy_wal_db, 60);
    age_file(&wal_sidecar, 60);

    let cold = collect_with_stats(&rig.home);
    let cold_stat = stat_for(&cold.stats, Provider::Agy);
    assert_eq!(cold_stat.files_discovered, 1, "{cold_stat:?}");
    assert_eq!(cold_stat.files_parsed, 1, "{cold_stat:?}");
    assert_eq!(cold_stat.shards_written, 1, "{cold_stat:?}");
    assert_exact_parity(&rig.home, Provider::Agy, "agy ctime cold");

    // Advance POSIX ctime only (chmod round-trip leaves dev, ino, len, and mtime identical).
    let before_file_stamp = FileStamp::capture(&agy_wal_db).expect("before file stamp");
    std::thread::sleep(Duration::from_millis(20));
    fs::set_permissions(&agy_wal_db, fs::Permissions::from_mode(0o644)).expect("chmod 644");
    fs::set_permissions(&agy_wal_db, fs::Permissions::from_mode(0o600)).expect("chmod 600");
    fs::set_permissions(&wal_sidecar, fs::Permissions::from_mode(0o644)).expect("wal chmod 644");
    fs::set_permissions(&wal_sidecar, fs::Permissions::from_mode(0o600)).expect("wal chmod 600");
    let after_file_stamp = FileStamp::capture(&agy_wal_db).expect("after file stamp");
    assert_ne!(
        (before_file_stamp.ctime_sec, before_file_stamp.ctime_nsec),
        (after_file_stamp.ctime_sec, after_file_stamp.ctime_nsec),
        "test fixture must actually advance POSIX ctime"
    );
    assert_eq!(
        (
            before_file_stamp.dev,
            before_file_stamp.ino,
            before_file_stamp.len,
            before_file_stamp.mtime_sec,
            before_file_stamp.mtime_nsec,
        ),
        (
            after_file_stamp.dev,
            after_file_stamp.ino,
            after_file_stamp.len,
            after_file_stamp.mtime_sec,
            after_file_stamp.mtime_nsec,
        ),
        "chmod must not alter dev/ino/len/mtime"
    );

    // Warm cycle: ctime-only churn must NOT reparse SQLite or rewrite any zstd shard.
    let warm = collect_with_stats(&rig.home);
    let warm_stat = stat_for(&warm.stats, Provider::Agy);
    assert_eq!(warm_stat.files_cache_hit, 1, "{warm_stat:?}");
    assert_eq!(warm_stat.files_parsed, 0, "{warm_stat:?}");
    assert_eq!(warm_stat.shards_written, 0, "{warm_stat:?}");
    assert!(!warm_stat.cache_written, "{warm_stat:?}");
    assert_eq!(warm_stat.logical_bytes_read, 0, "{warm_stat:?}");

    // Legacy v2 shards containing `ctime_sec`/`ctime_nsec` fields must deserialize
    // seamlessly on restart with zero reparse and zero shard rewrite.
    let key = path_cache_key(&agy_wal_db);
    let shard_path = rig
        .home
        .join("telemetry/agy")
        .join(CACHE_DIR_NAME)
        .join(shard_file_name(shard_index(&key)));
    let raw_bytes = zstd::stream::decode_all(fs::File::open(&shard_path).expect("open agy shard"))
        .expect("decode agy shard");
    let mut legacy_json: Value = serde_json::from_slice(&raw_bytes).expect("parse agy shard");
    let entry_stamp = &mut legacy_json["entries"][&key]["stamp"];
    entry_stamp["db"]["ctime_sec"] = json!(1);
    entry_stamp["db"]["ctime_nsec"] = json!(2);
    if entry_stamp["wal"].is_object() {
        entry_stamp["wal"]["ctime_sec"] = json!(3);
        entry_stamp["wal"]["ctime_nsec"] = json!(4);
    }
    let reencoded = zstd::stream::encode_all(
        serde_json::to_vec(&legacy_json)
            .expect("encode legacy")
            .as_slice(),
        3,
    )
    .expect("recompress legacy shard");
    fs::write(&shard_path, reencoded).expect("write legacy shard");

    clear_in_memory_cache(&rig.home);
    let restarted = collect_with_stats(&rig.home);
    let restarted_stat = stat_for(&restarted.stats, Provider::Agy);
    assert_eq!(restarted_stat.files_cache_hit, 1, "{restarted_stat:?}");
    assert_eq!(restarted_stat.files_parsed, 0, "{restarted_stat:?}");
    assert_eq!(restarted_stat.shards_written, 0, "{restarted_stat:?}");
    assert!(!restarted_stat.cache_written, "{restarted_stat:?}");
    assert_exact_parity(&rig.home, Provider::Agy, "agy legacy ctime shard restart");

    // Real WAL write must still invalidate cleanly and maintain parity.
    insert_agy_row(
        &conn,
        2,
        &agy_metadata_blob("gemini-3-pro", "resp-ctime-2", 1_778_000_050, 300, 50, 40),
    );
    age_file(&agy_wal_db, 60);
    age_file(&wal_sidecar, 60);

    let updated = collect_with_stats(&rig.home);
    let updated_stat = stat_for(&updated.stats, Provider::Agy);
    assert_eq!(updated_stat.files_parsed, 1, "{updated_stat:?}");
    assert_eq!(updated_stat.shards_written, 1, "{updated_stat:?}");
    assert_exact_parity(&rig.home, Provider::Agy, "agy real WAL insert");
}

#[test]
fn in_memory_cache_evicts_full_provider_stores_after_collect_while_keeping_warm_stamp_hits() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("evict-full-stores");
    let old = days_ago(3);

    let claude_session = "c1a0de00-0000-4000-8000-000000009701";
    let claude_file = claude_path(&rig.store, claude_session);
    append_line(
        &claude_file,
        &claude_line(
            claude_session,
            "m-9701",
            "r-9701",
            old,
            "claude-opus-5-5",
            [120, 40, 10, 30],
        ),
    );
    age_file(&claude_file, 60);

    let agy_db = rig.store.join("agy/conversations/agy-evict-session.db");
    let agy_conn = init_agy_db(&agy_db, false);
    insert_agy_row(
        &agy_conn,
        1,
        &agy_metadata_blob("gemini-3-pro", "resp-evict-1", 1_778_000_200, 200, 50, 25),
    );
    drop(agy_conn);
    age_file(&agy_db, 60);

    let cold = collect_with_stats(&rig.home);
    assert_eq!(stat_for(&cold.stats, Provider::Claude).files_parsed, 1);
    assert_eq!(stat_for(&cold.stats, Provider::Agy).files_parsed, 1);
    assert!(
        in_memory_stamp_count(&rig.home) >= 2,
        "lightweight in-memory StampIndex must stay populated for zero-I/O warm hits"
    );

    // Corrupt the on-disk Claude shard WITHOUT modifying any source file:
    // a warm unchanged cycle must hit the in-memory StampIndex without touching disk shards.
    let claude_key = path_cache_key(&claude_file);
    let claude_shard = rig
        .home
        .join("telemetry/claude")
        .join(CACHE_DIR_NAME)
        .join(shard_file_name(shard_index(&claude_key)));
    fs::write(&claude_shard, b"corrupt-zstd-payload").expect("corrupt shard");

    let warm = collect_with_stats(&rig.home);
    let warm_claude = stat_for(&warm.stats, Provider::Claude);
    assert_eq!(warm_claude.files_cache_hit, 1, "{warm_claude:?}");
    assert_eq!(warm_claude.files_parsed, 0, "{warm_claude:?}");
    assert!(!warm_claude.cache_written, "{warm_claude:?}");

    // After restart (clearing in-memory stamp index), loading from disk must isolate and
    // repair the corrupt shard, restore exact parity, and still drop full stores afterward.
    clear_in_memory_cache(&rig.home);
    let repaired = collect_with_stats(&rig.home);
    let repaired_claude = stat_for(&repaired.stats, Provider::Claude);
    assert_eq!(repaired_claude.files_parsed, 1, "{repaired_claude:?}");
    assert!(repaired_claude.cache_written, "{repaired_claude:?}");
    assert_exact_parity(
        &rig.home,
        Provider::Claude,
        "repaired after eviction restart",
    );
    assert!(in_memory_stamp_count(&rig.home) >= 2);
}

#[cfg(unix)]
#[test]
fn external_writer_shard_update_does_not_restore_stale_in_memory_projection() {
    use std::os::unix::fs::symlink;

    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("external-writer-stale-proj");
    let old = days_ago(3);

    let s1 = "c1a0de00-0000-4000-8000-000000009801";
    let s1_file = claude_path(&rig.store, s1);
    append_line(
        &s1_file,
        &claude_line(
            s1,
            "m-9801",
            "r-9801",
            old,
            "claude-opus-5-5",
            [100, 20, 5, 15],
        ),
    );
    age_file(&s1_file, 60);

    // Process A caches s1 in memory (StampIndex + CachedProjection).
    let first_a = collect_with_stats(&rig.home);
    assert_eq!(stat_for(&first_a.stats, Provider::Claude).files_parsed, 1);
    assert_eq!(
        read_projected_sessions(&rig.home, Provider::Claude).len(),
        1
    );

    // A second session file arrives on disk and an external writer (Process B,
    // simulated via a distinct symlink path sharing the same on-disk home)
    // updates the shards and projection before Process A runs again.
    let s2 = "c1a0de00-0000-4000-8000-000000009802";
    let s2_file = claude_path(&rig.store, s2);
    append_line(
        &s2_file,
        &claude_line(
            s2,
            "m-9802",
            "r-9802",
            old,
            "claude-opus-5-5",
            [200, 40, 10, 30],
        ),
    );
    age_file(&s2_file, 60);

    let proc_b_home = rig.root.join("home-proc-b");
    symlink(&rig.home, &proc_b_home).expect("symlink proc_b_home");
    let proc_b = collect_with_stats(&proc_b_home);
    clear_in_memory_cache(&proc_b_home);
    assert_eq!(stat_for(&proc_b.stats, Provider::Claude).files_parsed, 1);
    assert_eq!(
        read_projected_sessions(&rig.home, Provider::Claude).len(),
        2
    );

    // Process A now sees [s1, s2] != its StampIndex [s1], loads fresh shards
    // from disk (which already include s2), and MUST NOT short-circuit into
    // restore_projection() with its stale s1-only CachedProjection.
    let second_a = collect_with_stats(&rig.home);
    let stat_a = stat_for(&second_a.stats, Provider::Claude);
    assert_eq!(
        stat_a.files_parsed, 0,
        "fresh on-disk shards already hold s1+s2, so zero re-parses are needed: {stat_a:?}"
    );
    assert_eq!(
        read_projected_sessions(&rig.home, Provider::Claude).len(),
        2,
        "Process A must keep s1+s2 projection and never overwrite disk with stale s1-only bytes"
    );
    assert_exact_parity(
        &rig.home,
        Provider::Claude,
        "after external writer shard update",
    );
}

#[test]
fn antigravity_incremental_append_in_place_tail_mutation_and_replacement_keep_exact_parity() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("agy-incremental-cursor-e2e");

    let db_active = rig.store.join("agy/conversations/active-cursor.db");
    let db_quiet = rig.store.join("agy/conversations/quiet-cursor.db");
    let active_conn = init_agy_db(&db_active, true);
    for idx in 1..=60_i64 {
        insert_agy_row(
            &active_conn,
            idx,
            &agy_metadata_blob(
                "gemini-3-pro",
                &format!("resp-active-{idx}"),
                1_778_500_000 + idx as u64,
                100 + idx as u64,
                25,
                30,
            ),
        );
    }
    let quiet_conn = init_agy_db(&db_quiet, false);
    insert_agy_row(
        &quiet_conn,
        1,
        &agy_metadata_blob("gemini-3-pro", "resp-quiet-1", 1_778_500_000, 50, 10, 15),
    );
    drop(quiet_conn);

    let wal_sidecar = sidecar_path(&db_active, "-wal");
    age_file(&db_active, 60);
    age_file(&wal_sidecar, 60);
    age_file(&db_quiet, 60);

    // 1. Cold collect: both DBs parsed and exact parity with full uncached.
    let cold = collect_with_stats(&rig.home);
    let agy_cold = stat_for(&cold.stats, Provider::Agy);
    assert_eq!(agy_cold.files_discovered, 2, "{agy_cold:?}");
    assert_eq!(agy_cold.files_parsed, 2, "{agy_cold:?}");
    assert_exact_parity(&rig.home, Provider::Agy, "agy incremental cold");

    // 2. Multiple WAL appends: only active DB parsed, only its shard rewritten, exact parity.
    for idx in 61..=65_i64 {
        insert_agy_row(
            &active_conn,
            idx,
            &agy_metadata_blob(
                "gemini-3-pro",
                &format!("resp-active-{idx}"),
                1_778_500_000 + idx as u64,
                500,
                50,
                75,
            ),
        );
    }
    age_file(&wal_sidecar, 60);

    let after_append = collect_with_stats(&rig.home);
    let agy_append = stat_for(&after_append.stats, Provider::Agy);
    assert_eq!(agy_append.files_cache_hit, 1, "{agy_append:?}");
    assert_eq!(agy_append.files_parsed, 1, "{agy_append:?}");
    assert_eq!(agy_append.shards_written, 1, "{agy_append:?}");
    assert_exact_parity(&rig.home, Provider::Agy, "agy incremental after appends");

    // 3. In-place mutation of tail row (idx = 65): must replace cleanly without double-counting.
    let mutated_blob = agy_metadata_blob(
        "gemini-3-pro",
        "resp-active-65",
        1_778_500_065,
        2_500,
        10,
        120,
    );
    {
        let mut stmt = active_conn
            .prepare("UPDATE gen_metadata SET data = ?1 WHERE idx = 65")
            .expect("prepare update");
        stmt.bind((1, mutated_blob.as_slice())).expect("bind blob");
        stmt.next().expect("update tail row");
    }
    age_file(&wal_sidecar, 60);

    let after_mutate = collect_with_stats(&rig.home);
    let agy_mutate = stat_for(&after_mutate.stats, Provider::Agy);
    assert_eq!(agy_mutate.files_cache_hit, 1, "{agy_mutate:?}");
    assert_eq!(agy_mutate.files_parsed, 1, "{agy_mutate:?}");
    assert_exact_parity(
        &rig.home,
        Provider::Agy,
        "agy incremental after in-place tail update",
    );

    // 4. Truncate & replace active DB with a smaller DB at the same path: clean reset to full parse.
    drop(active_conn);
    let _ = fs::remove_file(&wal_sidecar);
    let _ = fs::remove_file(sidecar_path(&db_active, "-shm"));
    fs::remove_file(&db_active).expect("remove old active db");
    let replaced_conn = init_agy_db(&db_active, false);
    insert_agy_row(
        &replaced_conn,
        1,
        &agy_metadata_blob("gemini-3-pro", "resp-replaced-1", 1_778_600_000, 77, 11, 22),
    );
    drop(replaced_conn);
    age_file(&db_active, 60);

    let after_replace = collect_with_stats(&rig.home);
    let agy_replace = stat_for(&after_replace.stats, Provider::Agy);
    assert_eq!(agy_replace.files_cache_hit, 1, "{agy_replace:?}");
    assert_eq!(agy_replace.files_parsed, 1, "{agy_replace:?}");
    assert_exact_parity(&rig.home, Provider::Agy, "agy after db replacement");

    // 5. Restart process: reload shards from disk -> 0 parses, 0 writes, exact parity.
    clear_in_memory_cache(&rig.home);
    let after_restart = collect_with_stats(&rig.home);
    let agy_restart = stat_for(&after_restart.stats, Provider::Agy);
    assert_eq!(agy_restart.files_cache_hit, 2, "{agy_restart:?}");
    assert_eq!(agy_restart.files_parsed, 0, "{agy_restart:?}");
    assert!(!agy_restart.cache_written, "{agy_restart:?}");
    assert!(!agy_restart.sessions_written, "{agy_restart:?}");
    assert_exact_parity(&rig.home, Provider::Agy, "agy after restart");
}

#[test]
fn antigravity_legacy_parser_v1_shard_rebuilds_cleanly_without_invalidating_other_providers() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("agy-parser-v1-upgrade");
    let old = days_ago(4);

    let claude_session = "c1a0de00-0000-4000-8000-000000009901";
    let claude_file = claude_path(&rig.store, claude_session);
    append_line(
        &claude_file,
        &claude_line(
            claude_session,
            "m-9901",
            "r-9901",
            old,
            "claude-opus-5-5",
            [150, 30, 0, 20],
        ),
    );
    age_file(&claude_file, 60);

    let agy_db = rig.store.join("agy/conversations/agy-v1-upgrade.db");
    let conn = init_agy_db(&agy_db, false);
    insert_agy_row(
        &conn,
        1,
        &agy_metadata_blob("gemini-3-pro", "resp-v1-1", 1_778_700_000, 320, 40, 60),
    );
    drop(conn);
    age_file(&agy_db, 60);

    let _cold = collect_with_stats(&rig.home);

    // Replace agy shard with a parser_version=1 envelope (legacy Vec<AntigravityUsageEvent> shape).
    let agy_shard_dir = rig.home.join("telemetry/agy").join(CACHE_DIR_NAME);
    fs::remove_dir_all(&agy_shard_dir).expect("clear agy shards");
    fs::create_dir_all(&agy_shard_dir).expect("recreate agy shard dir");
    let key = path_cache_key(&agy_db);
    let legacy_envelope = json!({
        "schema_version": 2,
        "parser_version": 1,
        "entries": {
            key.clone(): {
                "stamp": control_core::usage_ccusage_cache::SqliteStamp::capture(&agy_db).expect("stamp"),
                "value": []
            }
        }
    });
    let encoded = zstd::stream::encode_all(
        serde_json::to_vec(&legacy_envelope)
            .expect("serialize legacy")
            .as_slice(),
        3,
    )
    .expect("compress legacy");
    fs::write(
        agy_shard_dir.join(shard_file_name(shard_index(&key))),
        encoded,
    )
    .expect("write legacy agy shard");

    clear_in_memory_cache(&rig.home);
    let upgraded = collect_with_stats(&rig.home);

    let claude_stat = stat_for(&upgraded.stats, Provider::Claude);
    assert_eq!(claude_stat.files_cache_hit, 1, "{claude_stat:?}");
    assert_eq!(claude_stat.files_parsed, 0, "{claude_stat:?}");

    let agy_stat = stat_for(&upgraded.stats, Provider::Agy);
    assert_eq!(agy_stat.files_discovered, 1, "{agy_stat:?}");
    assert_eq!(agy_stat.files_parsed, 1, "{agy_stat:?}");
    assert!(agy_stat.cache_written, "{agy_stat:?}");
    assert_exact_parity(&rig.home, Provider::Agy, "agy legacy v1 shard upgrade");
}

fn agy_metadata_blob_opt(
    model: Option<&str>,
    response_id: Option<&str>,
    message_id: Option<&str>,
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
    if let Some(mid) = message_id {
        proto_bytes(7, mid.as_bytes(), &mut usage);
    }
    proto_varint(10, output, &mut usage);
    if let Some(rid) = response_id {
        proto_bytes(11, rid.as_bytes(), &mut usage);
    }

    let mut ts = Vec::new();
    proto_varint(1, ts_secs, &mut ts);
    let mut gen_info = Vec::new();
    proto_bytes(4, &ts, &mut gen_info);

    let mut chat_model = Vec::new();
    proto_bytes(4, &usage, &mut chat_model);
    proto_bytes(9, &gen_info, &mut chat_model);
    if let Some(m) = model {
        proto_bytes(19, m.as_bytes(), &mut chat_model);
    }

    let mut metadata = Vec::new();
    proto_bytes(1, &chat_model, &mut metadata);
    metadata
}

fn agy_step_metadata_blob(
    model: Option<&str>,
    response_id: Option<&str>,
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
    if let Some(rid) = response_id {
        proto_bytes(11, rid.as_bytes(), &mut usage);
    }

    let mut ts = Vec::new();
    proto_varint(1, ts_secs, &mut ts);

    let mut metadata = Vec::new();
    proto_bytes(8, &ts, &mut metadata);
    proto_bytes(9, &usage, &mut metadata);
    if let Some(m) = model {
        let mut model_info = Vec::new();
        proto_bytes(12, m.as_bytes(), &mut model_info);
        proto_bytes(24, &model_info, &mut metadata);
    }
    metadata
}

fn agy_test_shared_and_pricing() -> (
    ccusage_core::cli::SharedArgs,
    ccusage_core::pricing::PricingMap,
) {
    let mut shared = ccusage_core::cli::SharedArgs::with_defaults();
    shared.mode = ccusage_core::cli::CostMode::Calculate;
    shared.single_thread = true;
    shared.timezone = Some("UTC".to_string());
    let mut pricing = ccusage_core::pricing::PricingMap::default();
    let loaded = pricing.load_json(
        r#"{
            "gemini-3-pro": {
                "input_cost_per_token": 0.000001,
                "output_cost_per_token": 0.000002,
                "cache_creation_input_token_cost": 0.000001,
                "cache_read_input_token_cost": 0.0000001
            },
            "gemini-3.6-flash": {
                "input_cost_per_token": 0.000003,
                "output_cost_per_token": 0.000004
            }
        }"#,
    );
    assert_eq!(loaded, 2);
    (shared, pricing)
}

type ReducedEventTuple = (String, String, i64, u64, u64, u64, u64, f64, Option<String>);

fn collect_agy_reduced(
    dbs: &[(u32, ccusage_adapter_antigravity::AntigravityDbState)],
    shared: &ccusage_core::cli::SharedArgs,
    pricing: &ccusage_core::pricing::PricingMap,
) -> Vec<ReducedEventTuple> {
    let mut reducer = ccusage_adapter_antigravity::AntigravityStreamReducer::new();
    for (file_order, state) in dbs {
        reducer.push_db_state(*file_order, state.clone());
    }
    let mut out = Vec::new();
    reducer.finish_for_each(shared, pricing, |ev| {
        out.push((
            ev.session_id.to_string(),
            ev.model.to_string(),
            ev.timestamp.as_millis(),
            ev.input_tokens,
            ev.output_tokens,
            ev.cache_creation_tokens,
            ev.cache_read_tokens,
            ev.cost,
            ev.missing_pricing_model,
        ));
    });
    out
}

fn loaded_entries_to_tuples(entries: &[ccusage_core::LoadedEntry]) -> Vec<ReducedEventTuple> {
    entries
        .iter()
        .map(|entry| {
            let usage = entry.data.message.usage;
            (
                entry.session_id.to_string(),
                entry.model.clone().unwrap_or_default(),
                entry.timestamp.as_millis(),
                usage.input_tokens,
                usage.output_tokens,
                usage.cache_creation_token_count(),
                usage.cache_read_input_tokens,
                entry.cost,
                entry.missing_pricing_model.clone(),
            )
        })
        .collect()
}

#[test]
fn antigravity_incremental_cursor_skips_sealed_rows_on_2000_row_db_append() {
    let root = private_dir("agy-cursor-2000-append");
    let db_path = root.join("large-incremental.db");
    let conn = init_agy_db(&db_path, false);
    conn.execute("BEGIN TRANSACTION;").expect("begin");
    {
        let mut gen_stmt = conn
            .prepare("INSERT INTO gen_metadata (idx, data) VALUES (?1, ?2)")
            .expect("prepare gen");
        let mut step_stmt = conn
            .prepare("INSERT INTO steps (idx, metadata) VALUES (?1, ?2)")
            .expect("prepare step");
        for idx in 1..=2_000_i64 {
            let rid = format!("resp-{idx}");
            let ts = 1_778_000_000 + idx as u64;
            let gen_blob = agy_metadata_blob("gemini-3-pro", &rid, ts, 100 + idx as u64, 50, 30);
            gen_stmt.bind((1, idx)).expect("bind");
            gen_stmt.bind((2, gen_blob.as_slice())).expect("bind");
            gen_stmt.next().expect("insert gen");
            gen_stmt.reset().expect("reset gen");

            let step_blob = agy_step_metadata_blob(
                Some("gemini-3-pro"),
                Some(&rid),
                ts,
                100 + idx as u64,
                50,
                30,
            );
            step_stmt.bind((1, idx)).expect("bind");
            step_stmt.bind((2, step_blob.as_slice())).expect("bind");
            step_stmt.next().expect("insert step");
            step_stmt.reset().expect("reset step");
        }
    }
    conn.execute("COMMIT;").expect("commit");

    let (state1, stats1) =
        ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(&db_path, None, true)
            .expect("initial incremental parse");
    let state1 = state1.expect("non-empty state1");
    assert_eq!(stats1.gen_rows_scanned, 2_000);
    assert_eq!(stats1.step_rows_scanned, 2_000);
    assert!(state1.sealed_gen_idx.is_some());
    assert!(state1.sealed_step_idx.is_some());

    // Append 1 gen row + 1 step row at idx=2001.
    let gen_blob = agy_metadata_blob("gemini-3-pro", "resp-2001", 1_778_005_000, 9_999, 321, 700);
    insert_agy_row(&conn, 2_001, &gen_blob);
    let step_blob = agy_step_metadata_blob(
        Some("gemini-3-pro"),
        Some("resp-2001"),
        1_778_005_000,
        9_999,
        321,
        700,
    );
    {
        let mut step_stmt = conn
            .prepare("INSERT INTO steps (idx, metadata) VALUES (?1, ?2)")
            .expect("prepare step 2001");
        step_stmt.bind((1, 2_001_i64)).expect("bind");
        step_stmt.bind((2, step_blob.as_slice())).expect("bind");
        step_stmt.next().expect("insert step 2001");
    }
    drop(conn);

    let (state2, stats2) = ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(
        &db_path,
        Some(&state1),
        true,
    )
    .expect("incremental append parse");
    let state2 = state2.expect("non-empty state2");
    assert!(
        !stats2.fell_back_to_full,
        "single append must NOT fall back to full scan: {stats2:?}"
    );
    let max_tail_scan = (ccusage_adapter_antigravity::AGY_TAIL_WINDOW as usize) + 2;
    assert!(
        stats2.gen_rows_scanned <= max_tail_scan,
        "expected <= {max_tail_scan} gen rows scanned, got {}",
        stats2.gen_rows_scanned
    );
    assert!(
        stats2.step_rows_scanned <= max_tail_scan,
        "expected <= {max_tail_scan} step rows scanned, got {}",
        stats2.step_rows_scanned
    );

    let (shared, pricing) = agy_test_shared_and_pricing();
    let full_events = ccusage_adapter_antigravity::parse_db_file(&db_path)
        .expect("full parse")
        .expect("full events");
    let full_entries = ccusage_adapter_antigravity::finalize_events(full_events, &shared, &pricing);
    assert_eq!(
        collect_agy_reduced(&[(0, state2)], &shared, &pricing),
        loaded_entries_to_tuples(&full_entries)
    );

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn antigravity_incremental_cursor_replaces_in_place_tail_and_running_step_without_double_counting()
{
    let root = private_dir("agy-cursor-inplace-running");
    let db_path = root.join("in-place-mutate.db");
    let conn = sqlite::open(&db_path).expect("open");
    conn.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB NOT NULL);")
        .expect("create gen");
    conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, status INTEGER, metadata BLOB);")
        .expect("create steps");
    conn.execute("CREATE TABLE trajectory_metadata_blob (data BLOB);")
        .expect("create traj");

    {
        let mut gen_ins = conn
            .prepare("INSERT INTO gen_metadata (idx, data) VALUES (?1, ?2)")
            .expect("gen_ins");
        let mut step_ins = conn
            .prepare("INSERT INTO steps (idx, status, metadata) VALUES (?1, ?2, ?3)")
            .expect("step_ins");
        for idx in 1..=100_i64 {
            let rid = (idx != 100).then(|| format!("gen-mut-{idx}"));
            let gen_blob = agy_metadata_blob_opt(
                Some("gemini-3-pro"),
                rid.as_deref(),
                None,
                1_778_100_000 + idx as u64,
                100 + idx as u64,
                0,
                20,
            );
            gen_ins.bind((1, idx)).expect("bind");
            gen_ins.bind((2, gen_blob.as_slice())).expect("bind");
            gen_ins.next().expect("insert gen");
            gen_ins.reset().expect("reset gen");

            // Step 60 is status=2 (RUNNING), older than 100 - AGY_TAIL_WINDOW!
            let status: i64 = if idx == 60 { 2 } else { 3 };
            let step_rid = format!("step-mut-{idx}");
            let step_blob = agy_step_metadata_blob(
                Some("gemini-3-pro"),
                Some(&step_rid),
                1_778_100_000 + idx as u64,
                if idx == 60 { 50 } else { 10 + idx as u64 },
                0,
                if idx == 60 { 5 } else { 12 },
            );
            step_ins.bind((1, idx)).expect("bind");
            step_ins.bind((2, status)).expect("bind");
            step_ins.bind((3, step_blob.as_slice())).expect("bind");
            step_ins.next().expect("insert step");
            step_ins.reset().expect("reset step");
        }
    }

    let (state1, _) =
        ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(&db_path, None, true)
            .expect("state1");
    let state1 = state1.expect("non-empty state1");
    assert!(
        state1.open_running_step_idxs.contains(&60),
        "RUNNING step (status=2) at idx=60 must stay tracked in open_running_step_idxs: {:?}",
        state1.open_running_step_idxs
    );

    // Mutate un-keyed tail gen row 100 IN PLACE (decreasing tokens!) and finish RUNNING step 60 (status 2 -> 3).
    let updated_gen_100 =
        agy_metadata_blob_opt(Some("gemini-3-pro"), None, None, 1_778_100_100, 42, 0, 9);
    {
        let mut gen_upd = conn
            .prepare("UPDATE gen_metadata SET data = ?1 WHERE idx = 100")
            .expect("gen_upd");
        gen_upd.bind((1, updated_gen_100.as_slice())).expect("bind");
        gen_upd.next().expect("update gen 100");
    }
    let finished_step_60 = agy_step_metadata_blob(
        Some("gemini-3-pro"),
        Some("step-mut-60"),
        1_778_100_060,
        1_234,
        0,
        500,
    );
    {
        let mut step_upd = conn
            .prepare("UPDATE steps SET status = 3, metadata = ?1 WHERE idx = 60")
            .expect("step_upd");
        step_upd
            .bind((1, finished_step_60.as_slice()))
            .expect("bind");
        step_upd.next().expect("update step 60");
    }
    drop(conn);

    let (state2, stats2) = ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(
        &db_path,
        Some(&state1),
        true,
    )
    .expect("state2");
    let state2 = state2.expect("non-empty state2");
    assert!(
        !stats2.fell_back_to_full,
        "in-place tail + running step update should stay incremental: {stats2:?}"
    );

    let (shared, pricing) = agy_test_shared_and_pricing();
    let full_entries = ccusage_adapter_antigravity::finalize_events(
        ccusage_adapter_antigravity::parse_db_file(&db_path)
            .expect("full")
            .expect("events"),
        &shared,
        &pricing,
    );
    assert_eq!(
        collect_agy_reduced(&[(0, state2)], &shared, &pricing),
        loaded_entries_to_tuples(&full_entries)
    );

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn antigravity_incremental_cursor_restarts_cleanly_on_truncation_boundary_edit_and_replacement() {
    let root = private_dir("agy-cursor-truncate-replace");
    let db_path = root.join("truncate-restart.db");
    let conn = init_agy_db(&db_path, false);
    for idx in 1..=80_i64 {
        insert_agy_row(
            &conn,
            idx,
            &agy_metadata_blob(
                "gemini-3-pro",
                &format!("trunc-{idx}"),
                1_778_200_000 + idx as u64,
                100 + idx as u64,
                0,
                20,
            ),
        );
    }

    let (state1, _) =
        ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(&db_path, None, true)
            .expect("state1");
    let state1 = state1.expect("non-empty state1");
    let sealed_idx = state1.sealed_gen_idx.expect("sealed_gen_idx");

    // Case A: allow_incremental = false (inode change / shrink / replacement) forces clean full parse.
    let (state_forced, stats_forced) =
        ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(
            &db_path,
            Some(&state1),
            false,
        )
        .expect("forced full");
    assert!(stats_forced.fell_back_to_full);
    assert!(state_forced.is_some());

    // Case B: mutating the sealed boundary row length triggers full-parse fallback.
    let longer_blob = agy_metadata_blob(
        "gemini-3.6-flash",
        "mutated-boundary-response-with-much-longer-payload",
        1_778_200_500,
        999_999,
        0,
        88_888,
    );
    {
        let mut stmt = conn
            .prepare("UPDATE gen_metadata SET data = ?1 WHERE idx = ?2")
            .expect("update boundary");
        stmt.bind((1, longer_blob.as_slice())).expect("bind");
        stmt.bind((2, sealed_idx)).expect("bind");
        stmt.next().expect("update");
    }
    let (state_boundary, stats_boundary) =
        ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(
            &db_path,
            Some(&state1),
            true,
        )
        .expect("boundary fallback");
    let state_boundary = state_boundary.expect("state_boundary");
    assert!(
        stats_boundary.fell_back_to_full,
        "mutating sealed boundary row length must fall back to full parse"
    );
    let (shared, pricing) = agy_test_shared_and_pricing();
    let full_boundary = ccusage_adapter_antigravity::finalize_events(
        ccusage_adapter_antigravity::parse_db_file(&db_path)
            .expect("full boundary")
            .expect("events"),
        &shared,
        &pricing,
    );
    assert_eq!(
        collect_agy_reduced(&[(0, state_boundary)], &shared, &pricing),
        loaded_entries_to_tuples(&full_boundary)
    );

    // Case C: truncate rows so max(idx) < sealed_gen_idx.
    conn.execute(format!(
        "DELETE FROM gen_metadata WHERE idx > {}",
        sealed_idx - 10
    ))
    .expect("truncate");
    drop(conn);

    let (state_trunc, stats_trunc) =
        ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(
            &db_path,
            Some(&state1),
            true,
        )
        .expect("truncate fallback");
    let state_trunc = state_trunc.expect("state_trunc");
    assert!(
        stats_trunc.fell_back_to_full,
        "truncating max(idx) < sealed_gen_idx must fall back to full parse"
    );
    let full_trunc = ccusage_adapter_antigravity::finalize_events(
        ccusage_adapter_antigravity::parse_db_file(&db_path)
            .expect("full trunc")
            .expect("events"),
        &shared,
        &pricing,
    );
    assert_eq!(
        collect_agy_reduced(&[(0, state_trunc)], &shared, &pricing),
        loaded_entries_to_tuples(&full_trunc)
    );

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn antigravity_stream_reducer_matches_discovery_order_in_reverse_shard_order() {
    let root = private_dir("agy-stream-reverse-order");
    let db_a = root.join("a/first.db");
    let db_b = root.join("b/second.db");
    let db_c = root.join("c/third.db");

    // Transitive 3-DB chain: A has default model + k1, B has gemini-3-pro + k2, C has gemini-3.6-flash + (k1, k2).
    {
        let c = init_agy_db(&db_a, false);
        insert_agy_row(
            &c,
            1,
            &agy_metadata_blob_opt(None, Some("k1"), None, 1_778_300_000, 100, 0, 20),
        );
    }
    {
        let c = init_agy_db(&db_b, false);
        insert_agy_row(
            &c,
            1,
            &agy_metadata_blob_opt(
                Some("gemini-3-pro"),
                None,
                Some("k2"),
                1_778_300_001,
                200,
                0,
                40,
            ),
        );
    }
    {
        let c = init_agy_db(&db_c, false);
        insert_agy_row(
            &c,
            1,
            &agy_metadata_blob_opt(
                Some("gemini-3.6-flash"),
                Some("k1"),
                Some("k2"),
                1_778_300_002,
                300,
                0,
                60,
            ),
        );
    }

    let state_a =
        ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(&db_a, None, true)
            .expect("a")
            .0
            .expect("state_a");
    let state_b =
        ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(&db_b, None, true)
            .expect("b")
            .0
            .expect("state_b");
    let state_c =
        ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(&db_c, None, true)
            .expect("c")
            .0
            .expect("state_c");

    let (shared, pricing) = agy_test_shared_and_pricing();
    let mut full_raw = Vec::new();
    for p in [&db_a, &db_b, &db_c] {
        full_raw.extend(
            ccusage_adapter_antigravity::parse_db_file(p)
                .expect("full")
                .expect("events"),
        );
    }
    let full_entries = ccusage_adapter_antigravity::finalize_events(full_raw, &shared, &pricing);

    // Feed in adversarial reverse order: C (2), then A (0), then B (1).
    let reduced = collect_agy_reduced(
        &[(2, state_c), (0, state_a), (1, state_b)],
        &shared,
        &pricing,
    );
    assert_eq!(reduced, loaded_entries_to_tuples(&full_entries));
    assert_eq!(reduced.len(), 1);
    assert_eq!(
        reduced[0].0, "first",
        "earliest file_order session must win"
    );
    assert_eq!(
        reduced[0].1, "gemini-3-pro",
        "earliest non-default model in discovery order (B before C) must win"
    );

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn antigravity_incremental_cursor_detects_same_length_boundary_edit() {
    let root = private_dir("agy-cursor-same-len-boundary");
    let db_path = root.join("same-len-boundary.db");
    let conn = init_agy_db(&db_path, false);
    for idx in 1..=80_i64 {
        insert_agy_row(
            &conn,
            idx,
            &agy_metadata_blob(
                "gemini-3-pro",
                &format!("same-{idx:04}"),
                1_778_250_000 + idx as u64,
                1000,
                0,
                200,
            ),
        );
    }

    let (state1, _) =
        ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(&db_path, None, true)
            .expect("state1");
    let state1 = state1.expect("non-empty state1");
    let sealed_idx = state1.sealed_gen_idx.expect("sealed_gen_idx");

    let original_blob = agy_metadata_blob(
        "gemini-3-pro",
        &format!("same-{sealed_idx:04}"),
        1_778_250_000 + sealed_idx as u64,
        1000,
        0,
        200,
    );
    // Same varint width (1000 -> 1001, 200 -> 201) produces identical byte length.
    let same_len_blob = agy_metadata_blob(
        "gemini-3-pro",
        &format!("same-{sealed_idx:04}"),
        1_778_250_000 + sealed_idx as u64,
        1001,
        0,
        201,
    );
    assert_eq!(
        original_blob.len(),
        same_len_blob.len(),
        "fixture must keep identical blob length"
    );
    {
        let mut stmt = conn
            .prepare("UPDATE gen_metadata SET data = ?1 WHERE idx = ?2")
            .expect("prepare same-len update");
        stmt.bind((1, same_len_blob.as_slice())).expect("bind");
        stmt.bind((2, sealed_idx)).expect("bind");
        stmt.next().expect("update");
    }
    drop(conn);

    let (state2, stats2) = ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(
        &db_path,
        Some(&state1),
        true,
    )
    .expect("state2");
    let state2 = state2.expect("non-empty state2");
    assert!(
        stats2.fell_back_to_full,
        "same-length boundary row edit must be detected via content hash and trigger full parse"
    );

    let (shared, pricing) = agy_test_shared_and_pricing();
    let full_entries = ccusage_adapter_antigravity::finalize_events(
        ccusage_adapter_antigravity::parse_db_file(&db_path)
            .expect("full")
            .expect("events"),
        &shared,
        &pricing,
    );
    assert_eq!(
        collect_agy_reduced(&[(0, state2)], &shared, &pricing),
        loaded_entries_to_tuples(&full_entries)
    );

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn antigravity_stream_reducer_matches_full_dedup_on_four_event_transitive_chain() {
    let root = private_dir("agy-stream-4-event-abcd");
    let db_a = root.join("01/a.db");
    let db_b = root.join("02/b.db");
    let db_c = root.join("03/c.db");
    let db_d = root.join("04/d.db");

    // Counterexample in discovery order:
    // A: response:X, default model
    // B: message:Y,  M1 (gemini-3-pro)
    // C: response:X, M2 (gemini-3.6-flash) -> full reducer assigns M2 to A before D bridges A+B
    // D: response:X + message:Y, M3 (gemini-2.5-pro) -> bridges A (M2) with B (M1); A keeps M2!
    {
        let c = init_agy_db(&db_a, false);
        insert_agy_row(
            &c,
            1,
            &agy_metadata_blob_opt(None, Some("X"), None, 1_778_400_000, 100, 0, 10),
        );
    }
    {
        let c = init_agy_db(&db_b, false);
        insert_agy_row(
            &c,
            1,
            &agy_metadata_blob_opt(
                Some("gemini-3-pro"),
                None,
                Some("Y"),
                1_778_400_001,
                200,
                0,
                20,
            ),
        );
    }
    {
        let c = init_agy_db(&db_c, false);
        insert_agy_row(
            &c,
            1,
            &agy_metadata_blob_opt(
                Some("gemini-3.6-flash"),
                Some("X"),
                None,
                1_778_400_002,
                300,
                0,
                30,
            ),
        );
    }
    {
        let c = init_agy_db(&db_d, false);
        insert_agy_row(
            &c,
            1,
            &agy_metadata_blob_opt(
                Some("gemini-2.5-pro"),
                Some("X"),
                Some("Y"),
                1_778_400_003,
                400,
                0,
                40,
            ),
        );
    }

    let load_state = |p: &Path| {
        ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(p, None, true)
            .expect("inc")
            .0
            .expect("state")
    };
    let s_a = load_state(&db_a);
    let s_b = load_state(&db_b);
    let s_c = load_state(&db_c);
    let s_d = load_state(&db_d);

    let (shared, pricing) = agy_test_shared_and_pricing();
    let mut full_raw = Vec::new();
    for p in [&db_a, &db_b, &db_c, &db_d] {
        full_raw.extend(
            ccusage_adapter_antigravity::parse_db_file(p)
                .expect("full")
                .expect("events"),
        );
    }
    let full_entries = ccusage_adapter_antigravity::finalize_events(full_raw, &shared, &pricing);
    let expected = loaded_entries_to_tuples(&full_entries);
    assert_eq!(expected.len(), 1);
    assert_eq!(expected[0].1, "gemini-3.6-flash", "full reducer picks M2");

    // Feed in adversarial shard order: D (3), B (1), A (0), C (2).
    let reduced = collect_agy_reduced(
        &[
            (3, s_d.clone()),
            (1, s_b.clone()),
            (0, s_a.clone()),
            (2, s_c.clone()),
        ],
        &shared,
        &pricing,
    );
    assert_eq!(
        reduced, expected,
        "streaming reducer must match full reducer on 4-event A/B/C/D transitive bridge"
    );

    // Also test forward order.
    let reduced_fwd =
        collect_agy_reduced(&[(0, s_a), (1, s_b), (2, s_c), (3, s_d)], &shared, &pricing);
    assert_eq!(reduced_fwd, expected);

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn antigravity_incremental_cursor_tracks_long_running_step_beyond_256_rows_without_full_scan() {
    let root = private_dir("agy-cursor-long-running-step");
    let db_path = root.join("long-running.db");
    let conn = sqlite::open(&db_path).expect("open");
    conn.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB NOT NULL);")
        .expect("create gen");
    conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, status INTEGER, metadata BLOB);")
        .expect("create steps");
    conn.execute("CREATE TABLE trajectory_metadata_blob (data BLOB);")
        .expect("create traj");

    conn.execute("BEGIN TRANSACTION;").expect("begin");
    {
        let mut gen_ins = conn
            .prepare("INSERT INTO gen_metadata (idx, data) VALUES (?1, ?2)")
            .expect("gen_ins");
        let mut step_ins = conn
            .prepare("INSERT INTO steps (idx, status, metadata) VALUES (?1, ?2, ?3)")
            .expect("step_ins");
        let gen_blob = agy_metadata_blob("gemini-3-pro", "gen-1", 1_778_500_000, 100, 0, 20);
        gen_ins.bind((1, 1_i64)).expect("bind");
        gen_ins.bind((2, gen_blob.as_slice())).expect("bind");
        gen_ins.next().expect("insert gen");

        for idx in 1..=400_i64 {
            // Step 10 is RUNNING (status=2) — 390 rows behind max_step (400)!
            let status: i64 = if idx == 10 { 2 } else { 3 };
            let step_blob = agy_step_metadata_blob(
                Some("gemini-3-pro"),
                Some(&format!("long-step-{idx}")),
                1_778_500_000 + idx as u64,
                if idx == 10 { 50 } else { 10 + idx as u64 },
                0,
                if idx == 10 { 5 } else { 12 },
            );
            step_ins.bind((1, idx)).expect("bind");
            step_ins.bind((2, status)).expect("bind");
            step_ins.bind((3, step_blob.as_slice())).expect("bind");
            step_ins.next().expect("insert step");
            step_ins.reset().expect("reset step");
        }
    }
    conn.execute("COMMIT;").expect("commit");

    let (state1, _) =
        ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(&db_path, None, true)
            .expect("state1");
    let state1 = state1.expect("non-empty state1");
    // Watermark must still advance past step 10 (no 390-row freeze!).
    assert!(
        state1.sealed_step_idx.is_some_and(|sealed| sealed >= 300),
        "long-running step at idx=10 must be tracked individually without freezing sealed_step_idx: {:?}",
        state1.sealed_step_idx
    );

    // Finish step 10 (status 2 -> 3) with final token count AND append step 401.
    let finished_10 = agy_step_metadata_blob(
        Some("gemini-3-pro"),
        Some("long-step-10"),
        1_778_500_010,
        7_777,
        0,
        888,
    );
    {
        let mut upd = conn
            .prepare("UPDATE steps SET status = 3, metadata = ?1 WHERE idx = 10")
            .expect("upd");
        upd.bind((1, finished_10.as_slice())).expect("bind");
        upd.next().expect("update 10");
    }
    let step_401 = agy_step_metadata_blob(
        Some("gemini-3-pro"),
        Some("long-step-401"),
        1_778_500_401,
        500,
        0,
        50,
    );
    {
        let mut ins = conn
            .prepare("INSERT INTO steps (idx, status, metadata) VALUES (401, 3, ?1)")
            .expect("ins 401");
        ins.bind((1, step_401.as_slice())).expect("bind");
        ins.next().expect("insert 401");
    }
    drop(conn);

    let (state2, stats2) = ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(
        &db_path,
        Some(&state1),
        true,
    )
    .expect("state2");
    let state2 = state2.expect("non-empty state2");
    assert!(
        !stats2.fell_back_to_full,
        "finishing long-running step must stay incremental: {stats2:?}"
    );
    let max_scan = (ccusage_adapter_antigravity::AGY_TAIL_WINDOW as usize) + 4;
    assert!(
        stats2.step_rows_scanned <= max_scan,
        "expected <= {max_scan} step rows scanned (tail + tracked running step), got {}",
        stats2.step_rows_scanned
    );

    let (shared, pricing) = agy_test_shared_and_pricing();
    let full_entries = ccusage_adapter_antigravity::finalize_events(
        ccusage_adapter_antigravity::parse_db_file(&db_path)
            .expect("full")
            .expect("events"),
        &shared,
        &pricing,
    );
    assert_eq!(
        collect_agy_reduced(&[(0, state2)], &shared, &pricing),
        loaded_entries_to_tuples(&full_entries)
    );

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn antigravity_incremental_cursor_advances_watermark_across_null_metadata_steps_without_status() {
    let root = private_dir("agy-cursor-null-steps-no-status");
    let db_path = root.join("null-steps.db");
    let conn = init_agy_db(&db_path, false);
    conn.execute("BEGIN TRANSACTION;").expect("begin");
    insert_agy_row(
        &conn,
        1,
        &agy_metadata_blob("gemini-3-pro", "gen-null-1", 1_778_600_000, 100, 0, 20),
    );
    {
        let mut ins = conn
            .prepare("INSERT INTO steps (idx, metadata) VALUES (?1, NULL)")
            .expect("ins null");
        for idx in 1..=500_i64 {
            ins.bind((1, idx)).expect("bind");
            ins.next().expect("insert");
            ins.reset().expect("reset");
        }
    }
    conn.execute("COMMIT;").expect("commit");

    let (state1, _) =
        ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(&db_path, None, true)
            .expect("state1");
    let state1 = state1.expect("state1");
    assert!(
        state1.sealed_step_idx.is_some_and(|sealed| sealed >= 480),
        "NULL-metadata steps without status column must still advance sealed_step_idx: {:?}",
        state1.sealed_step_idx
    );

    // Append one real metadata step at 501; incremental parse must scan only the tail.
    let step_501 = agy_step_metadata_blob(
        Some("gemini-3-pro"),
        Some("step-501"),
        1_778_600_501,
        250,
        0,
        30,
    );
    {
        let mut ins = conn
            .prepare("INSERT INTO steps (idx, metadata) VALUES (501, ?1)")
            .expect("ins 501");
        ins.bind((1, step_501.as_slice())).expect("bind");
        ins.next().expect("insert 501");
    }
    drop(conn);

    let (state2, stats2) = ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(
        &db_path,
        Some(&state1),
        true,
    )
    .expect("state2");
    let state2 = state2.expect("state2");
    assert!(!stats2.fell_back_to_full);
    assert_eq!(stats2.step_rows_scanned, 1);

    let (shared, pricing) = agy_test_shared_and_pricing();
    let full_entries = ccusage_adapter_antigravity::finalize_events(
        ccusage_adapter_antigravity::parse_db_file(&db_path)
            .expect("full")
            .expect("events"),
        &shared,
        &pricing,
    );
    assert_eq!(
        collect_agy_reduced(&[(0, state2)], &shared, &pricing),
        loaded_entries_to_tuples(&full_entries)
    );

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn antigravity_lossless_intra_db_dedup_omits_originals_payload_in_serialized_state() {
    let root = private_dir("agy-lossless-dedup-no-originals-bloat");
    let db_path = root.join("lossless-step-gen.db");
    let conn = init_agy_db(&db_path, false);
    conn.execute("BEGIN TRANSACTION;").expect("begin");
    for idx in 1..=25_i64 {
        let resp_id = format!("resp-lossless-{idx}");
        let ts = 1_778_700_000 + idx as u64;
        // Identical response_id + concrete model + same provider across step and gen_metadata
        // (100% of real production intra-DB collisions) must collapse losslessly without
        // serializing duplicate `originals` arrays into shards.
        insert_agy_row(
            &conn,
            idx,
            &agy_metadata_blob("gemini-3-pro", &resp_id, ts, 200 + idx as u64, 10, 40),
        );
        let step_blob = agy_step_metadata_blob(
            Some("gemini-3-pro"),
            Some(&resp_id),
            ts,
            200 + idx as u64,
            10,
            40,
        );
        let mut ins = conn
            .prepare("INSERT INTO steps (idx, metadata) VALUES (?1, ?2)")
            .expect("ins step");
        ins.bind((1, idx)).expect("bind idx");
        ins.bind((2, step_blob.as_slice())).expect("bind blob");
        ins.next().expect("insert step");
    }
    conn.execute("COMMIT;").expect("commit");
    drop(conn);

    let (state, _) =
        ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(&db_path, None, true)
            .expect("parse incremental");
    let state = state.expect("non-empty state");
    assert_eq!(
        state.sealed_events.len() + state.tail_events.len(),
        25,
        "25 colliding step+gen pairs must collapse to 25 deduped events"
    );
    let serialized = serde_json::to_string(&state).expect("serialize state");
    assert!(
        !serialized.contains("\"originals\""),
        "lossless intra-DB step+gen collisions must NOT serialize `originals` payload into shards (prevents 3-4x shard & RAM bloat)"
    );

    let (shared, pricing) = agy_test_shared_and_pricing();
    let full_entries = ccusage_adapter_antigravity::finalize_events(
        ccusage_adapter_antigravity::parse_db_file(&db_path)
            .expect("full")
            .expect("events"),
        &shared,
        &pricing,
    );
    assert_eq!(
        collect_agy_reduced(&[(0, state)], &shared, &pricing),
        loaded_entries_to_tuples(&full_entries)
    );

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn antigravity_v2_stale_shard_is_invalidated_by_parser_version_bump() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("agy-v2-stale-shard-invalidation");

    let agy_db = rig.store.join("agy/conversations/agy-v2-bridge.db");
    let conn = init_agy_db(&agy_db, false);
    insert_agy_row(
        &conn,
        1,
        &agy_metadata_blob_opt(None, Some("resp-x"), None, 1_778_710_001, 100, 0, 20),
    );
    insert_agy_row(
        &conn,
        2,
        &agy_metadata_blob_opt(
            Some("gemini-2.5-flash"),
            None,
            Some("msg-y"),
            1_778_710_002,
            100,
            0,
            20,
        ),
    );
    insert_agy_row(
        &conn,
        3,
        &agy_metadata_blob_opt(
            Some("gemini-3-pro"),
            Some("resp-x"),
            None,
            1_778_710_003,
            100,
            0,
            20,
        ),
    );
    insert_agy_row(
        &conn,
        4,
        &agy_metadata_blob_opt(
            Some("gemini-2.5-pro"),
            Some("resp-x"),
            Some("msg-y"),
            1_778_710_004,
            100,
            0,
            20,
        ),
    );
    drop(conn);
    age_file(&agy_db, 60);

    let _cold = collect_with_stats(&rig.home);

    // Overwrite the Antigravity shard with a stale parser_version=2 envelope (as written by
    // pre-fix commit 9ebc10820 without boundary fingerprints / originals).
    let agy_shard_dir = rig.home.join("telemetry/agy").join(CACHE_DIR_NAME);
    fs::remove_dir_all(&agy_shard_dir).expect("clear agy shards");
    fs::create_dir_all(&agy_shard_dir).expect("recreate agy shard dir");
    let key = path_cache_key(&agy_db);
    let stale_v2_envelope = json!({
        "schema_version": 2,
        "parser_version": 2,
        "entries": {
            key.clone(): {
                "stamp": control_core::usage_ccusage_cache::SqliteStamp::capture(&agy_db).expect("stamp"),
                "value": ccusage_adapter_antigravity::AntigravityDbState::default()
            }
        }
    });
    let encoded = zstd::stream::encode_all(
        serde_json::to_vec(&stale_v2_envelope)
            .expect("serialize stale v2")
            .as_slice(),
        3,
    )
    .expect("compress stale v2");
    fs::write(
        agy_shard_dir.join(shard_file_name(shard_index(&key))),
        encoded,
    )
    .expect("write stale v2 shard");

    clear_in_memory_cache(&rig.home);
    let upgraded = collect_with_stats(&rig.home);
    let agy_stat = stat_for(&upgraded.stats, Provider::Agy);
    assert_eq!(
        agy_stat.files_parsed, 1,
        "stale parser_version=2 agy shard must be invalidated and reparsed: {agy_stat:?}"
    );
    assert_exact_parity(&rig.home, Provider::Agy, "agy v2 stale shard invalidation");
}

#[test]
fn antigravity_v3_stale_shard_is_invalidated_by_parser_version_bump() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("agy-v3-stale-shard-invalidation");

    let agy_db = rig.store.join("agy/conversations/agy-v3-nullable.db");
    let conn = init_agy_db(&agy_db, false);
    insert_agy_row(
        &conn,
        1,
        &agy_metadata_blob_opt(
            Some("gemini-3-pro"),
            Some("resp-v3"),
            None,
            1_778_720_001,
            250,
            50,
            75,
        ),
    );
    drop(conn);
    age_file(&agy_db, 60);

    let _cold = collect_with_stats(&rig.home);

    // Overwrite the Antigravity shard with a stale parser_version=3 envelope (as written by
    // pre-fix commit ba8149cf0 before nullable steps.status nonnull_count tracking landed).
    let agy_shard_dir = rig.home.join("telemetry/agy").join(CACHE_DIR_NAME);
    fs::remove_dir_all(&agy_shard_dir).expect("clear agy shards");
    fs::create_dir_all(&agy_shard_dir).expect("recreate agy shard dir");
    let key = path_cache_key(&agy_db);
    let stale_v3_envelope = json!({
        "schema_version": 2,
        "parser_version": 3,
        "entries": {
            key.clone(): {
                "stamp": control_core::usage_ccusage_cache::SqliteStamp::capture(&agy_db).expect("stamp"),
                "value": ccusage_adapter_antigravity::AntigravityDbState::default()
            }
        }
    });
    let encoded = zstd::stream::encode_all(
        serde_json::to_vec(&stale_v3_envelope)
            .expect("serialize stale v3")
            .as_slice(),
        3,
    )
    .expect("compress stale v3");
    fs::write(
        agy_shard_dir.join(shard_file_name(shard_index(&key))),
        encoded,
    )
    .expect("write stale v3 shard");

    clear_in_memory_cache(&rig.home);
    let upgraded = collect_with_stats(&rig.home);
    let agy_stat = stat_for(&upgraded.stats, Provider::Agy);
    assert_eq!(
        agy_stat.files_parsed, 1,
        "stale parser_version=3 agy shard must be invalidated and reparsed: {agy_stat:?}"
    );
    assert_exact_parity(&rig.home, Provider::Agy, "agy v3 stale shard invalidation");
}

#[test]
fn antigravity_dropping_steps_status_column_preserves_tracked_running_step() {
    let root = private_dir("agy-drop-steps-status-tracked");
    let db_path = root.join("drop-status.db");
    let conn = init_agy_db(&db_path, false);
    conn.execute("DROP TABLE steps;").expect("drop steps");
    conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, status INTEGER, metadata BLOB);")
        .expect("create steps with status");
    conn.execute("BEGIN TRANSACTION;").expect("begin");
    insert_agy_row(
        &conn,
        1,
        &agy_metadata_blob("gemini-3-pro", "gen-drop-1", 1_778_720_000, 100, 0, 20),
    );
    let running_step_10 = agy_step_metadata_blob(
        Some("gemini-3-pro"),
        Some("step-drop-10"),
        1_778_720_010,
        333,
        11,
        44,
    );
    {
        let mut ins = conn
            .prepare("INSERT INTO steps (idx, status, metadata) VALUES (?1, ?2, ?3)")
            .expect("ins");
        for idx in 1..=400_i64 {
            ins.bind((1, idx)).expect("bind idx");
            if idx == 10 {
                ins.bind((2, 2_i64)).expect("bind running");
                ins.bind((3, running_step_10.as_slice()))
                    .expect("bind blob");
            } else {
                ins.bind((2, 3_i64)).expect("bind done");
                ins.bind((3, ())).expect("bind null");
            }
            ins.next().expect("insert");
            ins.reset().expect("reset");
        }
    }
    conn.execute("COMMIT;").expect("commit");

    let (state1, _) =
        ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(&db_path, None, true)
            .expect("state1");
    let state1 = state1.expect("state1");
    assert!(
        state1.open_running_step_idxs.contains(&10),
        "step 10 must be tracked while status=2: {:?}",
        state1.open_running_step_idxs
    );

    // Schema migration drops `status` column while keeping all rows (including step 10).
    conn.execute("BEGIN TRANSACTION;").expect("begin migrate");
    conn.execute("CREATE TABLE steps_new (idx INTEGER PRIMARY KEY, metadata BLOB);")
        .expect("create steps_new");
    conn.execute("INSERT INTO steps_new (idx, metadata) SELECT idx, metadata FROM steps;")
        .expect("copy steps");
    conn.execute("DROP TABLE steps;").expect("drop old steps");
    conn.execute("ALTER TABLE steps_new RENAME TO steps;")
        .expect("rename steps");
    conn.execute("COMMIT;").expect("commit migrate");
    drop(conn);

    let (state2, _) = ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(
        &db_path,
        Some(&state1),
        true,
    )
    .expect("state2");
    let state2 = state2.expect("state2");

    let (shared, pricing) = agy_test_shared_and_pricing();
    let full_entries = ccusage_adapter_antigravity::finalize_events(
        ccusage_adapter_antigravity::parse_db_file(&db_path)
            .expect("full")
            .expect("events"),
        &shared,
        &pricing,
    );
    assert_eq!(
        collect_agy_reduced(&[(0, state2)], &shared, &pricing),
        loaded_entries_to_tuples(&full_entries),
        "dropping steps.status column must never lose previously tracked running step 10"
    );

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn antigravity_backfilling_interior_null_step_without_status_keeps_exact_parity() {
    let root = private_dir("agy-backfill-null-step-no-status");
    let db_path = root.join("backfill-null.db");
    let conn = init_agy_db(&db_path, false);
    conn.execute("BEGIN TRANSACTION;").expect("begin");
    insert_agy_row(
        &conn,
        1,
        &agy_metadata_blob("gemini-3-pro", "gen-bf-1", 1_778_730_000, 100, 0, 20),
    );
    {
        let mut ins = conn
            .prepare("INSERT INTO steps (idx, metadata) VALUES (?1, NULL)")
            .expect("ins null");
        for idx in 1..=400_i64 {
            ins.bind((1, idx)).expect("bind");
            ins.next().expect("insert");
            ins.reset().expect("reset");
        }
    }
    conn.execute("COMMIT;").expect("commit");

    let (state1, _) =
        ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(&db_path, None, true)
            .expect("state1");
    let state1 = state1.expect("state1");
    assert!(
        state1.sealed_step_idx.is_some_and(|s| s >= 380),
        "NULL steps without status must advance watermark: {:?}",
        state1.sealed_step_idx
    );

    // Backfill interior step 10 with real token-bearing metadata (min=1 and boundary=384 stay NULL).
    let step_10 = agy_step_metadata_blob(
        Some("gemini-3-pro"),
        Some("step-bf-10"),
        1_778_730_010,
        777,
        22,
        88,
    );
    {
        let mut upd = conn
            .prepare("UPDATE steps SET metadata = ?1 WHERE idx = 10")
            .expect("upd 10");
        upd.bind((1, step_10.as_slice())).expect("bind");
        upd.next().expect("update 10");
    }
    drop(conn);

    let (state2, _) = ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(
        &db_path,
        Some(&state1),
        true,
    )
    .expect("state2");
    let state2 = state2.expect("state2");

    let (shared, pricing) = agy_test_shared_and_pricing();
    let full_entries = ccusage_adapter_antigravity::finalize_events(
        ccusage_adapter_antigravity::parse_db_file(&db_path)
            .expect("full")
            .expect("events"),
        &shared,
        &pricing,
    );
    assert_eq!(
        collect_agy_reduced(&[(0, state2)], &shared, &pricing),
        loaded_entries_to_tuples(&full_entries),
        "backfilling interior NULL metadata without status column must preserve exact parity"
    );

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn antigravity_adding_nullable_status_column_then_backfilling_null_step_keeps_exact_parity() {
    let root = private_dir("agy-add-nullable-status-backfill");
    let db_path = root.join("add-nullable-status.db");
    let conn = init_agy_db(&db_path, false);
    conn.execute("BEGIN TRANSACTION;").expect("begin");
    insert_agy_row(
        &conn,
        1,
        &agy_metadata_blob("gemini-3-pro", "gen-add-st-1", 1_778_740_000, 100, 0, 20),
    );
    {
        let mut ins = conn
            .prepare("INSERT INTO steps (idx, metadata) VALUES (?1, NULL)")
            .expect("ins null");
        for idx in 1..=400_i64 {
            ins.bind((1, idx)).expect("bind");
            ins.next().expect("insert");
            ins.reset().expect("reset");
        }
    }
    conn.execute("COMMIT;").expect("commit");

    let (state1, _) =
        ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(&db_path, None, true)
            .expect("state1");
    let state1 = state1.expect("state1");

    // Add nullable `status INTEGER` column (existing rows have status IS NULL, metadata IS NULL).
    conn.execute("ALTER TABLE steps ADD COLUMN status INTEGER;")
        .expect("add nullable status");

    let (state2, _) = ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(
        &db_path,
        Some(&state1),
        true,
    )
    .expect("state2");
    let state2 = state2.expect("state2");

    // Backfill interior step 10 with completed status=3 and token-bearing metadata.
    let step_10 = agy_step_metadata_blob(
        Some("gemini-3-pro"),
        Some("step-add-st-10"),
        1_778_740_010,
        777,
        22,
        88,
    );
    {
        let mut upd = conn
            .prepare("UPDATE steps SET status = 3, metadata = ?1 WHERE idx = 10")
            .expect("upd 10");
        upd.bind((1, step_10.as_slice())).expect("bind");
        upd.next().expect("update 10");
    }
    drop(conn);

    let (state3, _) = ccusage_adapter_antigravity::parse_db_file_incremental_with_stats(
        &db_path,
        Some(&state2),
        true,
    )
    .expect("state3");
    let state3 = state3.expect("state3");

    let (shared, pricing) = agy_test_shared_and_pricing();
    let full_entries = ccusage_adapter_antigravity::finalize_events(
        ccusage_adapter_antigravity::parse_db_file(&db_path)
            .expect("full")
            .expect("events"),
        &shared,
        &pricing,
    );
    assert_eq!(
        collect_agy_reduced(&[(0, state3)], &shared, &pricing),
        loaded_entries_to_tuples(&full_entries),
        "backfilling interior NULL-status step after adding nullable status column must preserve exact parity"
    );

    let _ = fs::remove_dir_all(&root);
}

fn write_file(path: &Path, body: &str) {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).expect("create parent dirs");
    }
    fs::write(path, body).expect("write test fixture");
}

#[test]
fn claude_stream_reducer_matches_finalize_in_reverse_shard_order_with_sidechains_and_cross_session()
{
    let root = private_dir("claude-stream-reducer-parity");
    let proj_dir = root.join("projects").join("demo-proj");
    fs::create_dir_all(&proj_dir).expect("mkdir proj");

    // File 0 (sess-a): streaming duplicate msg_1+req_1 (partial then complete with Fast speed),
    // parent msg_2 for sidechain replay, cross-session msg_3+req_3 (non-sidechain),
    // equal-timestamp tie pair, and stored costUSD.
    let f0 = proj_dir.join("sess-a.jsonl");
    write_file(
        &f0,
        &[
            r#"{"timestamp":"2027-01-01T10:00:01.000Z","sessionId":"sess-a","requestId":"req_1","message":{"id":"msg_1","model":"claude-sonnet-4-5-20250929","usage":{"input_tokens":100,"output_tokens":10,"cache_creation_input_tokens":0,"cache_read_input_tokens":0}}}"#,
            r#"{"timestamp":"2027-01-01T10:00:02.000Z","sessionId":"sess-a","requestId":"req_1","message":{"id":"msg_1","model":"claude-sonnet-4-5-20250929","usage":{"input_tokens":100,"output_tokens":50,"cache_creation_input_tokens":20,"cache_read_input_tokens":30,"speed":"fast"}}}"#,
            r#"{"timestamp":"2027-01-01T10:00:05.000Z","sessionId":"sess-a","requestId":"req_2","message":{"id":"msg_2","model":"claude-sonnet-4-5-20250929","usage":{"input_tokens":200,"output_tokens":40,"cache_creation_input_tokens":0,"cache_read_input_tokens":0}}}"#,
            r#"{"timestamp":"2027-01-01T10:00:08.000Z","sessionId":"sess-a","requestId":"req_3","costUSD":0.0123,"message":{"id":"msg_3","model":"claude-sonnet-4-5-20250929","usage":{"input_tokens":150,"output_tokens":30,"cache_creation_input_tokens":0,"cache_read_input_tokens":0}}}"#,
            r#"{"timestamp":"2027-01-01T10:00:10.000Z","sessionId":"sess-a","requestId":"req_tie_1","message":{"id":"msg_tie_1","model":"claude-sonnet-4-5-20250929","usage":{"input_tokens":10,"output_tokens":5,"cache_creation_input_tokens":0,"cache_read_input_tokens":0}}}"#,
            r#"{"timestamp":"2027-01-01T10:00:10.000Z","sessionId":"sess-a","requestId":"req_tie_2","message":{"id":"msg_tie_2","model":"claude-sonnet-4-5-20250929","usage":{"input_tokens":20,"output_tokens":6,"cache_creation_input_tokens":0,"cache_read_input_tokens":0}}}"#,
        ]
        .join("\n"),
    );

    // File 1 (sess-a-side): sidechain replay of msg_2 with DIFFERENT requestId at same timestamp,
    // plus cross-session duplicate of msg_3+req_3 (higher tokens as sidechain -> must LOSE to non-sidechain!).
    let f1 = proj_dir.join("sess-a-side.jsonl");
    write_file(
        &f1,
        &[
            r#"{"timestamp":"2027-01-01T10:00:05.000Z","sessionId":"sess-a","isSidechain":true,"requestId":"req_2_side","message":{"id":"msg_2","model":"claude-sonnet-4-5-20250929","usage":{"input_tokens":200,"output_tokens":40,"cache_creation_input_tokens":0,"cache_read_input_tokens":0}}}"#,
            r#"{"timestamp":"2027-01-01T10:00:08.000Z","sessionId":"sess-b","isSidechain":true,"requestId":"req_3","message":{"id":"msg_3","model":"claude-sonnet-4-5-20250929","usage":{"input_tokens":999,"output_tokens":999,"cache_creation_input_tokens":0,"cache_read_input_tokens":0}}}"#,
            r#"{"timestamp":"2027-01-01T10:00:12.000Z","sessionId":"sess-b","requestId":"req_4","message":{"id":"msg_4","model":"claude-opus-4-5-20251101","usage":{"input_tokens":80,"output_tokens":25,"cache_creation_input_tokens":5,"cache_read_input_tokens":15}}}"#,
        ]
        .join("\n"),
    );

    let parsed0 = ccusage_adapter_claude::parse_claude_file(&f0).expect("parse f0");
    let parsed1 = ccusage_adapter_claude::parse_claude_file(&f1).expect("parse f1");
    let (shared, pricing) = agy_test_shared_and_pricing();

    let expected = ccusage_adapter_claude::finalize_claude_files(
        &[parsed0.clone(), parsed1.clone()],
        &shared,
        &pricing,
    )
    .expect("finalize expected");
    let expected_tuples: Vec<_> = expected
        .iter()
        .map(|e| {
            let u = e.data.message.usage;
            (
                e.session_id.to_string(),
                e.model.clone().or_else(|| e.data.message.model.clone()),
                e.timestamp.as_millis(),
                e.data.timestamp.clone(),
                u.input_tokens,
                u.output_tokens,
                u.cache_creation_token_count(),
                u.cache_read_input_tokens,
                (e.cost * 1e9).round() as i64,
                e.stored_cost.map(|c| (c * 1e9).round() as i64),
                e.missing_pricing_model.clone(),
            )
        })
        .collect();

    // Feed in REVERSE discovery order (file_order 1 before file_order 0)!
    let mut reducer = ccusage_adapter_claude::ClaudeStreamReducer::new(&shared, &pricing);
    reducer.push_file(1, parsed1);
    reducer.push_file(0, parsed0);
    let mut actual_tuples = Vec::new();
    reducer.finish_for_each(|ev| {
        actual_tuples.push((
            ev.session_id.to_string(),
            ev.model.map(str::to_string),
            ev.timestamp.as_millis(),
            ev.timestamp_text.to_string(),
            ev.input_tokens,
            ev.output_tokens,
            ev.cache_creation_tokens,
            ev.cache_read_tokens,
            (ev.cost * 1e9).round() as i64,
            ev.stored_cost.map(|c| (c * 1e9).round() as i64),
            ev.missing_pricing_model.map(str::to_string),
        ));
    });

    assert_eq!(
        actual_tuples, expected_tuples,
        "ClaudeStreamReducer in reverse file order must match finalize_claude_files bit-for-bit"
    );

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn codex_stream_reducer_matches_aggregate_in_reverse_shard_order_with_parents_and_compaction() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("codex-stream-reducer-parity");
    // Ensure embedded pricing snapshots are installed against an empty isolated rig.
    let _ = collect_with_stats(&rig.home);
    let root = rig.root.join("direct");
    let sessions_dir = root.join("sessions");
    fs::create_dir_all(&sessions_dir).expect("mkdir sessions");

    let parent_id = "11111111-2222-3333-4444-555555555555";
    let child_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee";
    let root_path = sessions_dir.join(format!("rollout-2027-01-01T10-00-00-{parent_id}.jsonl"));
    let child_path = sessions_dir.join(format!("rollout-2027-01-01T10-05-00-{child_id}.jsonl"));

    write_file(
        &root_path,
        &[
            format!(
                r#"{{"timestamp":"2027-01-01T10:00:00.000Z","type":"session_meta","payload":{{"id":"{parent_id}","timestamp":"2027-01-01T10:00:00.000Z"}}}}"#
            ),
            r#"{"timestamp":"2027-01-01T10:00:01.000Z","type":"turn_context","payload":{"model":"gpt-5.2-codex"}}"#.to_string(),
            r#"{"timestamp":"2027-01-01T10:00:02.000Z","type":"event_msg","payload":{"type":"token_count","info":{"last_token_usage":{"input_tokens":500,"cached_input_tokens":100,"output_tokens":80,"reasoning_output_tokens":20,"total_tokens":580},"total_token_usage":{"input_tokens":500,"cached_input_tokens":100,"output_tokens":80,"reasoning_output_tokens":20,"total_tokens":580}}}}"#.to_string(),
            r#"{"timestamp":"2027-01-01T10:02:00.000Z","type":"event_msg","payload":{"type":"token_count","info":{"last_token_usage":{"input_tokens":300,"cached_input_tokens":50,"output_tokens":40,"reasoning_output_tokens":10,"total_tokens":340},"total_token_usage":{"input_tokens":800,"cached_input_tokens":150,"output_tokens":120,"reasoning_output_tokens":30,"total_tokens":920}}}}"#.to_string(),
        ]
        .join("\n"),
    );

    // Forked child replays parent's first event before adding its own new event.
    write_file(
        &child_path,
        &[
            format!(
                r#"{{"timestamp":"2027-01-01T10:05:00.000Z","type":"session_meta","payload":{{"id":"{child_id}","forked_from_id":"{parent_id}","timestamp":"2027-01-01T10:05:00.000Z"}}}}"#
            ),
            r#"{"timestamp":"2027-01-01T10:05:01.000Z","type":"turn_context","payload":{"model":"gpt-5.2-codex"}}"#.to_string(),
            r#"{"timestamp":"2027-01-01T10:05:02.000Z","type":"event_msg","payload":{"type":"token_count","info":{"last_token_usage":{"input_tokens":500,"cached_input_tokens":100,"output_tokens":80,"reasoning_output_tokens":20,"total_tokens":580},"total_token_usage":{"input_tokens":500,"cached_input_tokens":100,"output_tokens":80,"reasoning_output_tokens":20,"total_tokens":580}}}}"#.to_string(),
            r#"{"timestamp":"2027-01-01T10:06:00.000Z","type":"event_msg","payload":{"type":"token_count","info":{"last_token_usage":{"input_tokens":700,"cached_input_tokens":200,"output_tokens":90,"reasoning_output_tokens":15,"total_tokens":790},"total_token_usage":{"input_tokens":1200,"cached_input_tokens":300,"output_tokens":170,"reasoning_output_tokens":35,"total_tokens":1370}}}}"#.to_string(),
        ]
        .join("\n"),
    );

    let root_cached = ccusage_adapter_codex::parse_codex_file(&root_path).expect("parse root");
    let child_cached = ccusage_adapter_codex::parse_codex_file(&child_path).expect("parse child");
    assert_eq!(child_cached.parent_id.as_deref(), Some(parent_id));

    let (shared, _) = agy_test_shared_and_pricing();
    let expected = ccusage_adapter_codex::aggregate_cached_files(
        &[root_cached.clone(), child_cached.clone()],
        &shared,
        ccusage_core::cli::AgentReportKind::Session,
    )
    .expect("aggregate expected");

    let mut reducer = ccusage_adapter_codex::CodexStreamReducer::new(
        &shared,
        ccusage_core::cli::AgentReportKind::Session,
    );
    reducer.push_root_file(0, &root_cached).expect("push root");
    reducer.register_parent_file(0, &root_cached);
    reducer
        .push_child_file(1, Some(0), &child_cached)
        .expect("push child");
    let actual = reducer.finish();

    let norm = |groups: &std::collections::BTreeMap<String, ccusage_adapter_codex::CodexGroup>| {
        groups
            .iter()
            .map(|(k, g)| {
                (
                    k.clone(),
                    g.input_tokens,
                    g.cached_input_tokens,
                    g.cache_creation_tokens,
                    g.output_tokens,
                    g.reasoning_output_tokens,
                    g.total_tokens,
                    g.last_activity.clone(),
                )
            })
            .collect::<Vec<_>>()
    };
    assert_eq!(
        norm(&actual),
        norm(&expected),
        "CodexStreamReducer must match aggregate_cached_files bit-for-bit across forked parent replay"
    );

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn codex_streaming_collector_handles_volatile_parent_and_child_with_exact_parity() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("codex-streaming-volatile-parent-child");

    let parent_id = "22222222-3333-4444-5555-666666666666";
    let child_id = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff";
    let parent_path = rig
        .store
        .join("codex/sessions/2027/01/01")
        .join(format!("rollout-2027-01-01T11-00-00-{parent_id}.jsonl"));
    let child_path = rig
        .store
        .join("codex/sessions/2027/01/01")
        .join(format!("rollout-2027-01-01T11-05-00-{child_id}.jsonl"));

    write_file(
        &parent_path,
        &[
            format!(
                r#"{{"timestamp":"2027-01-01T11:00:00.000Z","type":"session_meta","payload":{{"id":"{parent_id}","timestamp":"2027-01-01T11:00:00.000Z"}}}}"#
            ),
            r#"{"timestamp":"2027-01-01T11:00:01.000Z","type":"turn_context","payload":{"model":"gpt-5.2-codex"}}"#.to_string(),
            r#"{"timestamp":"2027-01-01T11:00:02.000Z","type":"event_msg","payload":{"type":"token_count","info":{"last_token_usage":{"input_tokens":400,"cached_input_tokens":50,"output_tokens":60,"reasoning_output_tokens":10,"total_tokens":460},"total_token_usage":{"input_tokens":400,"cached_input_tokens":50,"output_tokens":60,"reasoning_output_tokens":10,"total_tokens":460}}}}"#.to_string(),
        ]
        .join("\n"),
    );
    write_file(
        &child_path,
        &[
            format!(
                r#"{{"timestamp":"2027-01-01T11:05:00.000Z","type":"session_meta","payload":{{"id":"{child_id}","forked_from_id":"{parent_id}","timestamp":"2027-01-01T11:05:00.000Z"}}}}"#
            ),
            r#"{"timestamp":"2027-01-01T11:05:01.000Z","type":"turn_context","payload":{"model":"gpt-5.2-codex"}}"#.to_string(),
            r#"{"timestamp":"2027-01-01T11:05:02.000Z","type":"event_msg","payload":{"type":"token_count","info":{"last_token_usage":{"input_tokens":400,"cached_input_tokens":50,"output_tokens":60,"reasoning_output_tokens":10,"total_tokens":460},"total_token_usage":{"input_tokens":400,"cached_input_tokens":50,"output_tokens":60,"reasoning_output_tokens":10,"total_tokens":460}}}}"#.to_string(),
            r#"{"timestamp":"2027-01-01T11:06:00.000Z","type":"event_msg","payload":{"type":"token_count","info":{"last_token_usage":{"input_tokens":900,"cached_input_tokens":100,"output_tokens":120,"reasoning_output_tokens":30,"total_tokens":1020},"total_token_usage":{"input_tokens":1300,"cached_input_tokens":150,"output_tokens":180,"reasoning_output_tokens":40,"total_tokens":1480}}}}"#.to_string(),
        ]
        .join("\n"),
    );

    // Deliberately DO NOT age parent_path or child_path -> BOTH are volatile (<2s mtime)!
    let collected = collect_with_stats(&rig.home);
    let codex_stat = stat_for(&collected.stats, Provider::Codex);
    assert_eq!(codex_stat.files_discovered, 2, "{codex_stat:?}");
    assert_eq!(codex_stat.files_volatile, 2, "{codex_stat:?}");
    assert_exact_parity(
        &rig.home,
        Provider::Codex,
        "codex streaming with volatile parent and child",
    );
}

fn write_aged_codex_rollout(path: &Path, lines: &[String]) {
    write_file(path, &format!("{}\n", lines.join("\n")));
    age_file(path, 600);
}

fn codex_fixture_parent_lines(session: &str, at: DateTime<Utc>, input: u64) -> Vec<String> {
    let mut lines = codex_meta_lines(session, None, at, "gpt-5.2-codex");
    let usage = [input, 0, 20];
    lines.push(codex_token_line(
        at + chrono::Duration::seconds(5),
        usage,
        usage,
    ));
    lines
}

fn codex_fork_fixture(store: &Path, child_id: &str, parent_id: &str, forked_at: DateTime<Utc>) {
    let child = codex_session_path(store, child_id, forked_at, false);
    let mut lines = codex_meta_lines(child_id, Some(parent_id), forked_at, "gpt-5.2-codex");
    lines.push(codex_token_line(
        forked_at + chrono::Duration::seconds(5),
        [400, 0, 20],
        [400, 0, 20],
    ));
    lines.push(codex_token_line(
        forked_at + chrono::Duration::minutes(1),
        [200, 0, 30],
        [600, 0, 50],
    ));
    write_aged_codex_rollout(&child, &lines);
}

fn set_codex_test_homes(first: &Path, second: &Path) {
    // SAFETY: the caller holds ENV_LOCK throughout the test, as in TestRig::new.
    // nosemgrep: rust.lang.security.unsafe-usage.unsafe-usage -- serialized under ENV_LOCK.
    unsafe {
        std::env::set_var(
            "CODEX_HOME",
            format!("{},{}", first.display(), second.display()),
        );
    }
}

fn collect_codex_inputs(
    home: &Path,
    context: &str,
    expected: &[(&str, u64)],
) -> ProviderCollectStats {
    collect_codex_inputs_at_volatility(home, context, expected, 0)
}

fn collect_codex_inputs_at_volatility(
    home: &Path,
    context: &str,
    expected: &[(&str, u64)],
    volatile_files: usize,
) -> ProviderCollectStats {
    let report = collect_with_stats(home);
    assert_exact_parity(home, Provider::Codex, context);
    let sessions = read_projected_sessions(home, Provider::Codex);
    let actual: BTreeMap<_, _> = sessions
        .iter()
        .map(|session| (session.id.as_str(), session.input))
        .collect();
    let expected: BTreeMap<_, _> = expected.iter().copied().collect();
    assert_eq!(actual, expected, "{context}");
    let stats = stat_for(&report.stats, Provider::Codex);
    assert_eq!(stats.files_volatile, volatile_files, "{context}: {stats:?}");
    stats.clone()
}

#[cfg(unix)]
#[test]
fn codex_incremental_refresh_reduces_unchanged_child_after_parent_replacement() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("codex-incremental-parent-replacement");
    let parent_id = "11111111-2222-4333-8444-555555555601";
    let child_id = "11111111-2222-4333-8444-555555555602";
    let at = days_ago(3);
    let parent = codex_session_path(&rig.store, parent_id, at, false);

    write_aged_codex_rollout(&parent, &codex_fixture_parent_lines(parent_id, at, 400));
    codex_fork_fixture(
        &rig.store,
        child_id,
        parent_id,
        at + chrono::Duration::minutes(5),
    );

    let before = [(parent_id, 400), (child_id, 200)];
    collect_codex_inputs(
        &rig.home,
        "cold cache with matching parent history",
        &before,
    );
    let warm = collect_codex_inputs(&rig.home, "warm cache before parent replacement", &before);
    assert_eq!(warm.files_cache_hit, 2, "{warm:?}");

    // Replace the parent's pre-fork event while retaining size and mtime.
    // An atomic replacement gives the new file a distinct inode without waiting for ctime.
    let original = fs::metadata(&parent).expect("original parent metadata");
    let mtime = original.modified().expect("original mtime");
    let replacement = parent.with_extension("replacement");
    write_aged_codex_rollout(
        &replacement,
        &codex_fixture_parent_lines(parent_id, at, 900),
    );
    fs::File::options()
        .write(true)
        .open(&replacement)
        .expect("open replacement")
        .set_modified(mtime)
        .expect("restore original mtime");
    fs::rename(&replacement, &parent).expect("replace cached parent");
    let replaced = fs::metadata(&parent).expect("replacement metadata");
    assert_eq!(replaced.len(), original.len());
    assert_eq!(replaced.modified().expect("replacement mtime"), mtime);
    assert_ne!(
        FileStamp::from_metadata(&replaced).ino,
        FileStamp::from_metadata(&original).ino,
    );

    // The child's original 400-token event is now billable, together with its own 200.
    let after = [(parent_id, 900), (child_id, 600)];
    let edited = collect_codex_inputs(&rig.home, "parent changed, child unchanged", &after);
    assert_eq!(edited.files_parsed, 1, "{edited:?}");
    assert_eq!(edited.files_cache_hit, 1, "{edited:?}");

    clear_in_memory_cache(&rig.home);
    let restarted = collect_codex_inputs(&rig.home, "restart after parent replacement", &after);
    assert_eq!(restarted.files_parsed, 0, "{restarted:?}");
}

#[test]
fn codex_incremental_refresh_tracks_duplicate_parent_selection_and_removal() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("codex-incremental-duplicate-parent");
    let other_store = rig.root.join("other-store");
    let first_home = rig.store.join("codex");
    let second_home = other_store.join("codex");
    let parent_id = "11111111-2222-4333-8444-555555555611";
    let duplicate_id = "11111111-2222-4333-8444-555555555612";
    let child_id = "11111111-2222-4333-8444-555555555613";
    let at = days_ago(3);
    let parent = codex_session_path(&rig.store, parent_id, at, false);
    let duplicate = codex_session_path(&other_store, duplicate_id, at, false);
    codex_fork_fixture(
        &rig.store,
        child_id,
        parent_id,
        at + chrono::Duration::minutes(5),
    );
    set_codex_test_homes(&first_home, &second_home);

    let child_only = [(child_id, 600)];
    collect_codex_inputs(
        &rig.home,
        "child cached before its parent appears",
        &child_only,
    );
    write_aged_codex_rollout(&parent, &codex_fixture_parent_lines(parent_id, at, 400));
    let parent_only = [(parent_id, 400), (child_id, 200)];
    let added = collect_codex_inputs(&rig.home, "matching parent added", &parent_only);
    assert_eq!(added.files_parsed, 1, "{added:?}");
    assert_eq!(added.files_cache_hit, 1, "{added:?}");

    // The two rollout paths have distinct output IDs but claim the same parent metadata ID.
    write_aged_codex_rollout(&duplicate, &codex_fixture_parent_lines(parent_id, at, 900));
    collect_codex_inputs(
        &rig.home,
        "nonmatching duplicate discovered after matching parent",
        &[(parent_id, 400), (duplicate_id, 900), (child_id, 200)],
    );

    // Change discovery order alone. The warm path must reconsider the selected parent.
    set_codex_test_homes(&second_home, &first_home);
    let duplicate_first = [(parent_id, 400), (duplicate_id, 900), (child_id, 600)];
    let reordered = collect_codex_inputs(
        &rig.home,
        "duplicate parent discovered first",
        &duplicate_first,
    );
    assert_eq!(reordered.files_parsed, 0, "{reordered:?}");
    assert_eq!(reordered.files_cache_hit, 3, "{reordered:?}");
    clear_in_memory_cache(&rig.home);
    collect_codex_inputs(
        &rig.home,
        "restart with duplicate parent first",
        &duplicate_first,
    );

    fs::remove_file(&duplicate).expect("remove winning duplicate");
    collect_codex_inputs(&rig.home, "fallback to matching parent", &parent_only);
    fs::remove_file(&parent).expect("remove remaining parent");
    collect_codex_inputs(&rig.home, "child with no remaining parent", &child_only);
    clear_in_memory_cache(&rig.home);
    collect_codex_inputs(
        &rig.home,
        "restart after both parents were removed",
        &child_only,
    );
}

#[test]
fn codex_incremental_refresh_reassigns_shared_compaction_after_discovery_reordering() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("codex-incremental-compaction-order");
    let other_store = rig.root.join("other-store");
    let first_home = rig.store.join("codex");
    let second_home = other_store.join("codex");
    let first_id = "11111111-2222-4333-8444-555555555621";
    let second_id = "11111111-2222-4333-8444-555555555622";
    let at = days_ago(3);
    let first_path = codex_session_path(&rig.store, first_id, at, false);
    let second_path = codex_session_path(&other_store, second_id, at, false);
    let write_rollout =
        |path: &Path, session: &str, regular_input: u64, compaction_input: u64, tier: &str| {
            let mut lines = codex_fixture_parent_lines(session, at, regular_input);
            lines.extend([
                json!({
                    "type": "event_msg",
                    "timestamp": rfc3339(at + chrono::Duration::seconds(9)),
                    "payload": {
                        "type": "thread_settings_applied",
                        "thread_settings": {"service_tier": tier},
                    },
                })
                .to_string(),
                json!({
                    "type": "token_usage_record",
                    "timestamp": rfc3339(at + chrono::Duration::seconds(10)),
                    "payload": {
                        "response_id": "shared-compaction",
                        "model": "gpt-5.4",
                        "usage": {"input_tokens": compaction_input, "output_tokens": 20},
                    },
                })
                .to_string(),
                json!({
                    "type": "compacted",
                    "payload": {"compaction_response_id": "shared-compaction"},
                })
                .to_string(),
            ]);
            write_aged_codex_rollout(path, &lines);
        };
    let second_cost = || {
        read_projected_sessions(&rig.home, Provider::Codex)
            .into_iter()
            .find(|session| session.id == second_id)
            .expect("second session")
            .cost_amount
            .expect("priced session")
    };

    write_rollout(&first_path, first_id, 100, 400, "standard");
    write_rollout(&second_path, second_id, 200, 600, "priority");
    set_codex_test_homes(&first_home, &second_home);
    collect_codex_inputs(
        &rig.home,
        "first source owns shared compaction",
        &[(first_id, 500), (second_id, 200)],
    );

    set_codex_test_homes(&second_home, &first_home);
    let second_wins = [(first_id, 100), (second_id, 800)];
    let reordered = collect_codex_inputs(
        &rig.home,
        "second source now owns shared compaction",
        &second_wins,
    );
    assert_eq!(reordered.files_parsed, 0, "{reordered:?}");
    assert_eq!(reordered.files_cache_hit, 2, "{reordered:?}");
    clear_in_memory_cache(&rig.home);
    collect_codex_inputs(
        &rig.home,
        "restart with second compaction copy first",
        &second_wins,
    );

    // The losing copy supplies Standard, which takes precedence over Fast for shared usage.
    let cost_with_standard_copy = second_cost();
    fs::remove_file(&first_path).expect("remove losing standard compaction copy");
    collect_codex_inputs(
        &rig.home,
        "winning copy keeps its usage but switches tier",
        &[(second_id, 800)],
    );
    assert!(second_cost() > cost_with_standard_copy);
    write_rollout(&first_path, first_id, 100, 400, "standard");
    collect_codex_inputs(
        &rig.home,
        "restored losing copy supplies the standard tier",
        &second_wins,
    );

    fs::remove_file(&second_path).expect("remove winning compaction copy");
    let remaining = [(first_id, 500)];
    collect_codex_inputs(
        &rig.home,
        "compaction falls back to remaining copy",
        &remaining,
    );
    clear_in_memory_cache(&rig.home);
    collect_codex_inputs(&rig.home, "restart with one compaction copy", &remaining);
}

#[test]
fn codex_incremental_refresh_dedupes_usage_across_rollouts_with_the_same_session_id() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("codex-incremental-shared-session");
    let other_store = rig.root.join("other-store");
    let session_id = "11111111-2222-4333-8444-555555555631";
    let at = days_ago(3);
    // Identical relative paths across separate homes produce the same adapter session ID.
    let first_path = codex_session_path(&rig.store, session_id, at, false);
    let second_path = codex_session_path(&other_store, session_id, at, false);
    let write_rollout = |path: &Path, unique_at: DateTime<Utc>, unique_input: u64| {
        let mut lines = codex_fixture_parent_lines(session_id, at, 100);
        lines.push(codex_token_line(
            unique_at,
            [unique_input, 0, 30],
            [100 + unique_input, 0, 50],
        ));
        write_aged_codex_rollout(path, &lines);
    };
    let first_unique_at = at + chrono::Duration::minutes(1);
    let second_unique_at = at + chrono::Duration::minutes(2);
    write_rollout(&first_path, first_unique_at, 200);
    set_codex_test_homes(&rig.store.join("codex"), &other_store.join("codex"));
    collect_codex_inputs(
        &rig.home,
        "first copy of a shared session",
        &[(session_id, 300)],
    );

    write_rollout(&second_path, second_unique_at, 300);
    let added = collect_codex_inputs(
        &rig.home,
        "shared event counted once across copies",
        &[(session_id, 600)],
    );
    assert_eq!(added.files_parsed, 1, "{added:?}");
    assert_eq!(added.files_cache_hit, 1, "{added:?}");

    write_rollout(&first_path, first_unique_at, 1_000);
    collect_codex_inputs(
        &rig.home,
        "only the first copy's unique event changed",
        &[(session_id, 1_400)],
    );
    fs::remove_file(&first_path).expect("remove first copy of shared session");
    let remaining = [(session_id, 400)];
    collect_codex_inputs(
        &rig.home,
        "shared event survives with second copy",
        &remaining,
    );
    clear_in_memory_cache(&rig.home);
    collect_codex_inputs(
        &rig.home,
        "restart with one copy of shared session",
        &remaining,
    );
}

#[test]
fn codex_incremental_refresh_reduces_again_when_the_same_rollouts_change_source_roots() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("codex-incremental-source-roots");
    let home = rig.store.join("codex");
    let first_org = home.join("org1");
    let second_org = home.join("org2");
    let session_id = "11111111-2222-4333-8444-555555555691";
    let at = days_ago(3);
    let relative = Path::new("sessions").join(format!(
        "rollout-{}-{session_id}.jsonl",
        at.format("%Y-%m-%dT%H-%M-%S")
    ));
    let first_path = first_org.join(&relative);
    let second_path = second_org.join(&relative);
    let lines = codex_fixture_parent_lines(session_id, at, 100);
    write_aged_codex_rollout(&first_path, &lines);
    write_aged_codex_rollout(&second_path, &lines);

    // The test rig initially sets CODEX_HOME to the ancestor. With no direct
    // sessions directory there, discovery recursively includes both organizations.
    let files = vec![first_path.clone(), second_path.clone()];
    let discovered_paths =
        || ccusage_adapter_codex::discover_codex_files().expect("discover rollouts");
    let raw_session_ids = || {
        [&first_path, &second_path].map(|path| {
            ccusage_adapter_codex::parse_codex_file(path)
                .expect("parse rollout")
                .events[0]
                .session_id
                .clone()
        })
    };
    assert_eq!(discovered_paths(), files);
    let rooted_at_ancestor = raw_session_ids();
    assert_ne!(rooted_at_ancestor[0], rooted_at_ancestor[1]);
    collect_codex_inputs(
        &rig.home,
        "ancestor root gives distinct adapter IDs",
        &[(session_id, 200)],
    );

    // The source-specific sessions directories drop the org prefix from each
    // adapter ID. The ordered absolute paths, file contents and stamps are unchanged.
    set_codex_test_homes(&first_org, &second_org);
    assert_eq!(discovered_paths(), files);
    let rooted_at_organizations = raw_session_ids();
    assert_eq!(rooted_at_organizations[0], rooted_at_organizations[1]);
    let deduplicated = [(session_id, 100)];
    let reprojected = collect_codex_inputs(
        &rig.home,
        "nested roots give a shared adapter ID",
        &deduplicated,
    );
    assert!(reprojected.sessions_written, "{reprojected:?}");

    clear_in_memory_cache(&rig.home);
    collect_codex_inputs(&rig.home, "restart with nested source roots", &deduplicated);
}

#[test]
fn codex_incremental_refresh_preserves_discovery_order_for_duplicate_timestamp_text() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("codex-incremental-duplicate-timestamp-text");
    let session_id = "11111111-2222-4333-8444-555555555681";
    let at = days_ago(3);
    let event_at = at + chrono::Duration::minutes(2);
    let first_path = codex_session_path(&rig.store, session_id, at, false);
    let first_shard = shard_index(&path_cache_key(&first_path));
    let (other_store, second_path, second_shard) = (0..=u8::MAX)
        .map(|index| {
            let store = rig.root.join(format!("other-store-{index}"));
            let path = codex_session_path(&store, session_id, at, false);
            let shard = shard_index(&path_cache_key(&path));
            (store, path, shard)
        })
        .find(|(_, _, shard)| *shard != first_shard)
        .expect("duplicate rollout in a different shard");
    let first_home = rig.store.join("codex");
    let second_home = other_store.join("codex");
    let ((lower_home, lower_path), (higher_home, higher_path)) = if first_shard < second_shard {
        ((&first_home, &first_path), (&second_home, &second_path))
    } else {
        ((&second_home, &second_path), (&first_home, &first_path))
    };

    let z_text = rfc3339(event_at);
    let offset_text = event_at.to_rfc3339_opts(SecondsFormat::Millis, false);
    let copied_usage = [100, 0, 20];
    let mut higher_lines = codex_meta_lines(session_id, None, at, "gpt-5.2-codex");
    higher_lines.push(codex_token_line(event_at, copied_usage, copied_usage));
    write_aged_codex_rollout(higher_path, &higher_lines);
    let mut lower_lines = codex_meta_lines(session_id, None, at, "gpt-5.2-codex");
    lower_lines.push(
        codex_token_line(event_at, copied_usage, copied_usage).replace(&z_text, &offset_text),
    );
    write_aged_codex_rollout(lower_path, &lower_lines);

    let activity = || {
        read_projected_sessions(&rig.home, Provider::Codex)
            .remove(0)
            .recorded_at
    };
    let once = [(session_id, 100)];
    set_codex_test_homes(lower_home, higher_home);
    collect_codex_inputs(&rig.home, "cold load in shard order", &once);
    let original_activity = activity();

    // Both events represent the same instant and usage. Discovery order decides
    // which duplicate supplies the original timestamp spelling.
    set_codex_test_homes(higher_home, lower_home);
    let reordered = collect_codex_inputs(
        &rig.home,
        "discovery order reversed relative to shards",
        &once,
    );
    assert_eq!(reordered.files_parsed, 0, "{reordered:?}");
    let reordered_activity = activity();
    assert_ne!(original_activity, reordered_activity);
    assert_eq!(
        DateTime::parse_from_rfc3339(&original_activity).expect("original activity timestamp"),
        DateTime::parse_from_rfc3339(&reordered_activity).expect("reordered activity timestamp"),
    );

    // Add earlier billable usage to the second copy. Its event at the latest
    // instant remains identical to the first copy after cumulative totals are reduced.
    lower_lines.pop().expect("copied usage line");
    lower_lines.push(codex_token_line(
        at + chrono::Duration::minutes(1),
        [30, 0, 5],
        [30, 0, 5],
    ));
    lower_lines.push(
        codex_token_line(event_at, copied_usage, [130, 0, 25]).replace(&z_text, &offset_text),
    );
    write_aged_codex_rollout(lower_path, &lower_lines);
    let edited = collect_codex_inputs(
        &rig.home,
        "earlier usage added while shard order differs",
        &[(session_id, 130)],
    );
    assert_eq!(edited.files_parsed, 1, "{edited:?}");
    assert_eq!(edited.files_cache_hit, 1, "{edited:?}");
    assert_eq!(activity(), reordered_activity);
}

#[test]
fn codex_incremental_refresh_keeps_a_new_child_volatile_until_it_settles() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("codex-incremental-fresh-child");
    let parent_id = "11111111-2222-4333-8444-555555555641";
    let child_id = "11111111-2222-4333-8444-555555555642";
    let at = days_ago(3);
    let forked_at = at + chrono::Duration::minutes(5);
    let parent = codex_session_path(&rig.store, parent_id, at, false);
    let child = codex_session_path(&rig.store, child_id, forked_at, false);
    write_aged_codex_rollout(&parent, &codex_fixture_parent_lines(parent_id, at, 400));
    collect_codex_inputs(
        &rig.home,
        "only the settled parent is cached",
        &[(parent_id, 400)],
    );

    codex_fork_fixture(&rig.store, child_id, parent_id, forked_at);
    // Keep the new child inside the freshness window even on a slow runner.
    // Event timestamps are supplied by the fixture and do not depend on mtime.
    fs::File::options()
        .write(true)
        .open(&child)
        .expect("open newly discovered child")
        .set_modified(SystemTime::now() + Duration::from_secs(3_600))
        .expect("set fresh child mtime");

    let expected = [(parent_id, 400), (child_id, 200)];
    let fresh = collect_codex_inputs_at_volatility(&rig.home, "new volatile child", &expected, 1);
    assert_eq!(fresh.files_parsed, 1, "{fresh:?}");
    assert_eq!(fresh.files_cache_hit, 1, "{fresh:?}");
    assert!(!fresh.cache_written, "{fresh:?}");
    assert!(fresh.sessions_written, "{fresh:?}");

    let fresh_again = collect_codex_inputs_at_volatility(
        &rig.home,
        "unchanged child is still volatile",
        &expected,
        1,
    );
    assert_eq!(fresh_again.files_parsed, 1, "{fresh_again:?}");
    assert_eq!(fresh_again.files_cache_hit, 1, "{fresh_again:?}");
    assert!(!fresh_again.cache_written, "{fresh_again:?}");
    assert!(!fresh_again.sessions_written, "{fresh_again:?}");

    age_file(&child, 600);
    let settled = collect_codex_inputs(&rig.home, "child settles into the source cache", &expected);
    assert_eq!(settled.files_parsed, 1, "{settled:?}");
    assert!(settled.cache_written, "{settled:?}");
    assert!(!settled.sessions_written, "{settled:?}");
    let warm = collect_codex_inputs(&rig.home, "settled child uses the warm cache", &expected);
    assert_eq!(warm.files_cache_hit, 2, "{warm:?}");
    assert_eq!(warm.files_parsed, 0, "{warm:?}");
    clear_in_memory_cache(&rig.home);
    let restarted = collect_codex_inputs(&rig.home, "settled child survives restart", &expected);
    assert_eq!(restarted.files_parsed, 0, "{restarted:?}");
}

#[test]
fn codex_incremental_refresh_notices_replaced_source_when_file_count_is_unchanged() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("codex-incremental-same-file-count");
    let parent_id = "11111111-2222-4333-8444-555555555651";
    let child_id = "11111111-2222-4333-8444-555555555652";
    let replacement_id = "11111111-2222-4333-8444-555555555653";
    let at = days_ago(3);
    let parent = codex_session_path(&rig.store, parent_id, at, false);
    let replacement = codex_session_path(&rig.store, replacement_id, at, false);
    write_aged_codex_rollout(&parent, &codex_fixture_parent_lines(parent_id, at, 400));
    codex_fork_fixture(
        &rig.store,
        child_id,
        parent_id,
        at + chrono::Duration::minutes(5),
    );

    let before = collect_codex_inputs(
        &rig.home,
        "child and matching parent before replacement",
        &[(parent_id, 400), (child_id, 200)],
    );
    fs::remove_file(&parent).expect("remove original parent");
    write_aged_codex_rollout(
        &replacement,
        &codex_fixture_parent_lines(replacement_id, at, 800),
    );

    let expected = [(replacement_id, 800), (child_id, 600)];
    let replaced = collect_codex_inputs(
        &rig.home,
        "unrelated replacement and orphaned child",
        &expected,
    );
    assert_eq!(before.files_discovered, 2, "{before:?}");
    assert_eq!(
        replaced.files_discovered, before.files_discovered,
        "{replaced:?}"
    );
    assert_eq!(replaced.files_cache_hit, 1, "{replaced:?}");
    assert_eq!(replaced.files_parsed, 1, "{replaced:?}");
    assert_eq!(replaced.files_removed, 1, "{replaced:?}");
    clear_in_memory_cache(&rig.home);
    let restarted = collect_codex_inputs(
        &rig.home,
        "restart after replacement at the same count",
        &expected,
    );
    assert_eq!(restarted.files_parsed, 0, "{restarted:?}");
}

#[test]
fn codex_incremental_refresh_reprices_unchanged_sources_after_service_tier_changes() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("codex-incremental-configured-tier");
    let session_id = "11111111-2222-4333-8444-555555555661";
    let at = days_ago(3);
    let rollout = codex_session_path(&rig.store, session_id, at, false);
    let config = rig.store.join("codex/config.toml");
    let mut lines = codex_meta_lines(session_id, None, at, "gpt-5.4");
    lines.push(codex_token_line(
        at + chrono::Duration::seconds(5),
        [100, 0, 20],
        [100, 0, 20],
    ));
    write_aged_codex_rollout(&rollout, &lines);

    let cost = || {
        read_projected_sessions(&rig.home, Provider::Codex)[0]
            .cost_amount
            .expect("priced session")
    };
    let expected = [(session_id, 100)];
    write_file(&config, "service_tier = \"standard\"\n");
    collect_codex_inputs(&rig.home, "configured standard service tier", &expected);
    let standard_cost = cost();
    assert!(standard_cost > 0.0);

    write_file(&config, "service_tier = \"priority\"\n");
    let repriced = collect_codex_inputs(
        &rig.home,
        "priority service tier with unchanged rollout",
        &expected,
    );
    let priority_cost = cost();
    assert!(
        priority_cost > standard_cost,
        "{standard_cost} -> {priority_cost}"
    );
    assert_eq!(repriced.files_cache_hit, 1, "{repriced:?}");
    assert_eq!(repriced.files_parsed, 0, "{repriced:?}");
    assert!(!repriced.cache_written, "{repriced:?}");
    assert!(repriced.sessions_written, "{repriced:?}");

    clear_in_memory_cache(&rig.home);
    let restarted =
        collect_codex_inputs(&rig.home, "restart with priority service tier", &expected);
    assert_eq!(restarted.files_parsed, 0, "{restarted:?}");
    assert!(!restarted.sessions_written, "{restarted:?}");

    fs::remove_file(&config).expect("remove the fixture's tier override");
    let reset = collect_codex_inputs(
        &rig.home,
        "deleted config restores standard pricing",
        &expected,
    );
    assert_eq!(cost(), standard_cost);
    assert_eq!(reset.files_parsed, 0, "{reset:?}");
    assert!(reset.sessions_written, "{reset:?}");
}

#[test]
fn codex_incremental_refresh_recovers_from_a_corrupt_dependent_parent_shard() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("codex-incremental-corrupt-parent-shard");
    let child_id = "11111111-2222-4333-8444-555555555671";
    let at = days_ago(3);
    let forked_at = at + chrono::Duration::minutes(5);
    let child = codex_session_path(&rig.store, child_id, forked_at, false);
    let child_shard = shard_index(&path_cache_key(&child));
    // The child's edit must select a different shard, leaving the damaged shard
    // to be discovered when reducing the affected parent and child together.
    let (parent_id, parent, parent_shard) = (0..=u8::MAX)
        .map(|index| {
            let id = format!("11111111-2222-4333-8444-555555556{index:03}");
            let path = codex_session_path(&rig.store, &id, at, false);
            let shard = shard_index(&path_cache_key(&path));
            (id, path, shard)
        })
        .find(|(_, _, shard)| *shard != child_shard)
        .expect("parent in a different shard");
    write_aged_codex_rollout(&parent, &codex_fixture_parent_lines(&parent_id, at, 400));
    codex_fork_fixture(&rig.store, child_id, &parent_id, forked_at);
    collect_codex_inputs(
        &rig.home,
        "cached matching parent and child",
        &[(&parent_id, 400), (child_id, 200)],
    );

    let parent_shard_path = rig
        .home
        .join("telemetry/codex")
        .join(CACHE_DIR_NAME)
        .join(shard_file_name(parent_shard));
    assert!(parent_shard_path.is_file(), "parent shard was populated");
    fs::write(&parent_shard_path, b"corrupt parent shard").expect("corrupt parent shard");
    append_line(
        &child,
        &codex_token_line(
            forked_at + chrono::Duration::minutes(2),
            [300, 0, 40],
            [900, 0, 90],
        ),
    );
    age_file(&child, 600);

    let expected = [(parent_id.as_str(), 400), (child_id, 500)];
    let recovered = collect_codex_inputs(
        &rig.home,
        "child edit recovers missing parent data",
        &expected,
    );
    assert!(recovered.files_parsed >= 1, "{recovered:?}");
    assert!(recovered.cache_written, "{recovered:?}");
    assert!(recovered.sessions_written, "{recovered:?}");
    let rebuilt_shard = fs::read(&parent_shard_path).expect("read rebuilt parent shard");
    zstd::stream::decode_all(rebuilt_shard.as_slice()).expect("rebuilt parent shard is readable");

    clear_in_memory_cache(&rig.home);
    let restarted = collect_codex_inputs(
        &rig.home,
        "restart reads the rebuilt parent shard",
        &expected,
    );
    assert_eq!(restarted.files_cache_hit, 2, "{restarted:?}");
    assert_eq!(restarted.files_parsed, 0, "{restarted:?}");
}

#[test]
fn codex_incremental_refresh_skips_an_unrelated_shard_on_an_independent_edit() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("codex-incremental-skip-unrelated-shard");
    let edited_id = "11111111-2222-4333-8444-555555555692";
    let at = days_ago(3);
    let edited_path = codex_session_path(&rig.store, edited_id, at, false);
    let edited_shard = shard_index(&path_cache_key(&edited_path));
    let (unchanged_id, unchanged_path, unchanged_shard) = (0..=u8::MAX)
        .map(|index| {
            let id = format!("11111111-2222-4333-8444-555555557{index:03}");
            let path = codex_session_path(&rig.store, &id, at, false);
            let shard = shard_index(&path_cache_key(&path));
            (id, path, shard)
        })
        .find(|(_, _, shard)| *shard != edited_shard)
        .expect("independent session in a different shard");
    write_aged_codex_rollout(
        &unchanged_path,
        &codex_fixture_parent_lines(&unchanged_id, at, 400),
    );
    write_aged_codex_rollout(
        &edited_path,
        &codex_fixture_parent_lines(edited_id, at, 100),
    );

    let before = [(edited_id, 100), (unchanged_id.as_str(), 400)];
    collect_codex_inputs(&rig.home, "cold load of independent sessions", &before);
    let warm = collect_codex_inputs(&rig.home, "warm load before shard corruption", &before);
    assert_eq!(warm.files_cache_hit, 2, "{warm:?}");
    assert_eq!(warm.files_parsed, 0, "{warm:?}");

    let unchanged_shard_path = rig
        .home
        .join("telemetry/codex")
        .join(CACHE_DIR_NAME)
        .join(shard_file_name(unchanged_shard));
    assert!(
        unchanged_shard_path.is_file(),
        "unrelated shard was populated"
    );
    let corruption = b"corrupt unrelated shard";
    fs::write(&unchanged_shard_path, corruption).expect("corrupt unrelated shard");
    let corrupted_stamp = FileStamp::capture(&unchanged_shard_path).expect("corrupted shard stamp");

    // Warm collection skips reducing unchanged input. The corrupt shard is a
    // sentinel for a full refresh that would otherwise read and rebuild it.
    let warm_corrupt =
        collect_codex_inputs(&rig.home, "unchanged input with corrupt shard", &before);
    assert_eq!(warm_corrupt.files_parsed, 0, "{warm_corrupt:?}");
    assert_eq!(warm_corrupt.logical_bytes_read, 0, "{warm_corrupt:?}");
    assert!(!warm_corrupt.cache_written, "{warm_corrupt:?}");

    write_aged_codex_rollout(
        &edited_path,
        &codex_fixture_parent_lines(edited_id, at, 1_000),
    );
    let after = [(edited_id, 1_000), (unchanged_id.as_str(), 400)];
    let edited = collect_codex_inputs(&rig.home, "edit with unrelated corrupt shard", &after);
    assert_eq!(edited.files_parsed, 1, "{edited:?}");
    assert_eq!(edited.files_cache_hit, 1, "{edited:?}");
    assert_eq!(
        FileStamp::capture(&unchanged_shard_path).expect("unrelated shard stamp"),
        corrupted_stamp,
    );
    assert_eq!(
        fs::read(&unchanged_shard_path)
            .expect("unrelated shard bytes")
            .as_slice(),
        corruption.as_slice(),
    );

    // Restart must restore a readable shard and the same projection. It may
    // recover the shard by any means available to the collector.
    clear_in_memory_cache(&rig.home);
    collect_codex_inputs(&rig.home, "restart recovers the unrelated shard", &after);
    let recovered_shard = fs::read(&unchanged_shard_path).expect("read recovered shard");
    zstd::stream::decode_all(recovered_shard.as_slice()).expect("recovered shard is readable");
}

#[test]
fn codex_isolated_usage_preserves_global_dedupe() {
    use ccusage_adapter_codex::{
        CodexCachedFile, CodexServiceTier, CodexStreamReducer, CodexTokenUsageEvent,
        aggregate_cached_files,
    };
    use ccusage_core::cli::{AgentReportKind, SharedArgs};
    use std::{collections::BTreeMap, path::PathBuf};

    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("codex-isolated-usage-parity");
    let _ = collect_with_stats(&rig.home);
    let shared = SharedArgs {
        timezone: Some("UTC".into()),
        ..SharedArgs::default()
    };
    let mut files = Vec::new();
    for i in 0..32 {
        let id = format!("session-{i}");
        let mut events = Vec::new();
        for n in 1..=64 {
            let event = CodexTokenUsageEvent {
                session_id: id.clone(),
                response_id: None,
                timestamp: "2026-09-01T00:00:01Z".into(),
                model: Some("gpt-5".into()),
                input_tokens: n,
                cached_input_tokens: 0,
                cache_creation_tokens: 0,
                output_tokens: 1,
                reasoning_output_tokens: 0,
                total_tokens: n + 1,
                is_fallback_model: false,
                service_tier: Some(CodexServiceTier::Fast),
            };
            events.push(event.clone());
            let mut duplicate = event;
            duplicate.service_tier = Some(CodexServiceTier::Standard);
            events.push(duplicate);
        }
        let mut response = events[0].clone();
        response.response_id = Some("shared-response".into());
        response.service_tier = Some(if i % 2 == 0 {
            CodexServiceTier::Standard
        } else {
            CodexServiceTier::Fast
        });
        events.push(response);
        files.push(CodexCachedFile {
            path: PathBuf::from(id.as_str()),
            session_id: id.clone(),
            meta_session_id: Some(id),
            parent_id: None,
            meta_timestamp: None,
            rewritten_burst_start: None,
            events,
            compaction_history: BTreeMap::new(),
        });
    }
    // Two files with the same session must use the global map.
    let mut shared_file = files[0].clone();
    shared_file.session_id = "shared-session".into();
    for event in &mut shared_file.events {
        event.session_id = shared_file.session_id.clone();
    }
    files.push(shared_file.clone());
    files.push(shared_file);

    let expected = aggregate_cached_files(&files, &shared, AgentReportKind::Session).unwrap();
    let mut reducer = CodexStreamReducer::new(&shared, AgentReportKind::Session);
    for (index, file) in files.iter().enumerate() {
        if index < 32 {
            reducer
                .push_child_file_isolated_usage(index, None, file, &file.session_id)
                .unwrap();
        } else {
            reducer.push_root_file(index, file).unwrap();
        }
    }
    assert_eq!(format!("{:?}", reducer.finish()), format!("{expected:?}"));

    let mut invalid = files[0].clone();
    invalid.events[0].session_id = "another-session".into();
    let mut reducer = CodexStreamReducer::new(&shared, AgentReportKind::Session);
    assert!(
        reducer
            .push_child_file_isolated_usage(0, None, &invalid, &invalid.session_id)
            .is_err()
    );
    assert!(reducer.finish().is_empty());
}

#[test]
fn codex_restart_normalizes_cached_event_session_id_to_source() {
    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    for shared_session in [false, true] {
        let rig = TestRig::new("codex-cached-event-session-id");
        let session_id = "11111111-2222-4333-8444-555555555673";
        let at = days_ago(3);
        let path = codex_session_path(&rig.store, session_id, at, false);
        let lines = codex_fixture_parent_lines(session_id, at, 400);
        write_aged_codex_rollout(&path, &lines);
        if shared_session {
            let other_store = rig.root.join("other-store");
            let other_path = codex_session_path(&other_store, session_id, at, false);
            write_aged_codex_rollout(&other_path, &lines);
            set_codex_test_homes(&rig.store.join("codex"), &other_store.join("codex"));
        }
        collect_codex_inputs(
            &rig.home,
            "source before cache alteration",
            &[(session_id, 400)],
        );

        let key = path_cache_key(&path);
        let shard_path = rig
            .home
            .join("telemetry/codex")
            .join(CACHE_DIR_NAME)
            .join(shard_file_name(shard_index(&key)));
        let decoded = zstd::stream::decode_all(fs::File::open(&shard_path).expect("open shard"))
            .expect("decode shard");
        let mut shard: Value = serde_json::from_slice(&decoded).expect("parse shard");
        let cached = &mut shard["entries"][&key]["value"];
        let file_id = cached["session_id"].as_str().expect("file ID").to_owned();
        let events = cached["events"].as_array_mut().expect("events");
        assert_eq!(events[0]["session_id"].as_str(), Some(file_id.as_str()));
        events[0]["session_id"] = json!("incorrect-cached-event-id");
        let encoded = zstd::stream::encode_all(
            serde_json::to_vec(&shard).expect("encode shard").as_slice(),
            3,
        )
        .expect("compress shard");
        fs::write(&shard_path, encoded).expect("write shard");

        clear_in_memory_cache(&rig.home);
        let restarted = collect_codex_inputs(
            &rig.home,
            "restart with mismatched cached event ID",
            &[(session_id, 400)],
        );
        assert_eq!(
            restarted.files_cache_hit,
            if shared_session { 2 } else { 1 },
            "{restarted:?}"
        );
        assert_eq!(restarted.files_parsed, 0, "{restarted:?}");
    }
}

#[test]
fn isolated_usage_matches_nested_parent_replay() {
    use ccusage_adapter_codex::{
        CodexCachedFile, CodexServiceTier, CodexStreamReducer, CodexTokenUsageEvent,
        aggregate_cached_files,
    };
    use ccusage_core::cli::{AgentReportKind, SharedArgs};
    use std::{collections::BTreeMap, path::PathBuf};

    let _guard = ENV_LOCK.lock().unwrap_or_else(PoisonError::into_inner);
    let rig = TestRig::new("codex-isolated-nested-replay");
    let _ = collect_with_stats(&rig.home);
    let shared = SharedArgs {
        timezone: Some("UTC".into()),
        ..SharedArgs::default()
    };
    let make_event = |id: &str, tokens, response: Option<&str>| CodexTokenUsageEvent {
        session_id: id.into(),
        response_id: response.map(str::to_owned),
        timestamp: "2026-09-01T00:00:01Z".into(),
        model: Some("gpt-5".into()),
        input_tokens: tokens,
        cached_input_tokens: 0,
        cache_creation_tokens: 0,
        output_tokens: 1,
        reasoning_output_tokens: 0,
        total_tokens: tokens + 1,
        is_fallback_model: false,
        service_tier: Some(CodexServiceTier::Fast),
    };
    let file = |id: &str, parent: Option<&str>, events| CodexCachedFile {
        path: PathBuf::from(id),
        session_id: id.into(),
        meta_session_id: Some(id.into()),
        parent_id: parent.map(str::to_owned),
        meta_timestamp: ccusage_core::parse_ts_timestamp("2026-09-01T00:00:02Z"),
        rewritten_burst_start: None,
        events,
        compaction_history: BTreeMap::from([(
            "response".into(),
            ccusage_core::parse_ts_timestamp("2026-09-01T00:00:01Z"),
        )]),
    };
    let files = vec![
        file(
            "root",
            None,
            vec![
                make_event("root", 10, None),
                make_event("root", 2, Some("response")),
            ],
        ),
        file(
            "child",
            Some("root"),
            vec![
                make_event("child", 10, None),
                make_event("child", 20, None),
                make_event("child", 2, Some("response")),
            ],
        ),
        file(
            "grandchild",
            Some("child"),
            vec![
                make_event("grandchild", 10, None),
                make_event("grandchild", 20, None),
                make_event("grandchild", 30, None),
                make_event("grandchild", 2, Some("response")),
            ],
        ),
    ];
    let expected = aggregate_cached_files(&files, &shared, AgentReportKind::Session).unwrap();
    let mut reducer = CodexStreamReducer::new(&shared, AgentReportKind::Session);
    reducer.register_parent_file(0, &files[0]);
    reducer.register_parent_file(1, &files[1]);
    for (index, file) in files.iter().enumerate() {
        let parent = index.checked_sub(1);
        reducer
            .push_child_file_isolated_usage(index, parent, file, &file.session_id)
            .unwrap();
    }
    assert_eq!(format!("{:?}", reducer.finish()), format!("{expected:?}"));
}
