//! Real-store benchmark and parity harness for per-file `ccusage` caching.
//!
//! Ignored by default because it reads this host's real provider session stores.
//! Writes cache and projection outputs only under `VIBECRAFTED_BENCH_HOME` (if
//! set) or cargo's test scratch directory.
//!
//! Run in release mode after compiling:
//! ```text
//! cargo test --release -p control-core --test usage_ccusage_bench --no-run
//! cargo test --release -p control-core --test usage_ccusage_bench -- --ignored --nocapture
//! ```

use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Instant;

use control_core::usage_ccusage::{
    PROJECTION_FILE, ProjectedSession, Provider, collect_provider_full_uncached,
    collect_with_stats, store_present,
};
use control_core::usage_ccusage_cache::{ProviderCollectStats, clear_in_memory_cache};
use serde_json::Value;

#[derive(Clone, Copy, Default)]
struct ProcessSample {
    cpu_user_ms: u64,
    cpu_sys_ms: u64,
    rusage_bytes_read: u64,
    rusage_bytes_written: u64,
    logical_writes: u64,
}

impl ProcessSample {
    fn capture() -> Self {
        let (cpu_user_ms, cpu_sys_ms) = sample_cpu_ms();
        let (rusage_bytes_read, rusage_bytes_written, logical_writes) = sample_disk_io();
        Self {
            cpu_user_ms,
            cpu_sys_ms,
            rusage_bytes_read,
            rusage_bytes_written,
            logical_writes,
        }
    }

    fn delta_since(self, earlier: Self) -> Self {
        Self {
            cpu_user_ms: self.cpu_user_ms.saturating_sub(earlier.cpu_user_ms),
            cpu_sys_ms: self.cpu_sys_ms.saturating_sub(earlier.cpu_sys_ms),
            rusage_bytes_read: self
                .rusage_bytes_read
                .saturating_sub(earlier.rusage_bytes_read),
            rusage_bytes_written: self
                .rusage_bytes_written
                .saturating_sub(earlier.rusage_bytes_written),
            logical_writes: self.logical_writes.saturating_sub(earlier.logical_writes),
        }
    }
}

#[cfg(unix)]
fn sample_cpu_ms() -> (u64, u64) {
    // SAFETY: `libc::rusage` is a plain C struct valid when zero-initialized,
    // and `getrusage(RUSAGE_SELF, &mut usage)` writes only into `usage`.
    // nosemgrep: rust.lang.security.unsafe-usage.unsafe-usage -- plain C rusage struct zeroed for read-only self-PID getrusage
    let mut usage: libc::rusage = unsafe { std::mem::zeroed() };
    // nosemgrep: rust.lang.security.unsafe-usage.unsafe-usage -- read-only libc::getrusage(RUSAGE_SELF) in benchmark harness
    let rc = unsafe { libc::getrusage(libc::RUSAGE_SELF, &raw mut usage) };
    if rc != 0 {
        return (0, 0);
    }
    let user_ms = u64::try_from(usage.ru_utime.tv_sec)
        .unwrap_or(0)
        .saturating_mul(1000)
        .saturating_add(u64::try_from(usage.ru_utime.tv_usec).unwrap_or(0) / 1000);
    let sys_ms = u64::try_from(usage.ru_stime.tv_sec)
        .unwrap_or(0)
        .saturating_mul(1000)
        .saturating_add(u64::try_from(usage.ru_stime.tv_usec).unwrap_or(0) / 1000);
    (user_ms, sys_ms)
}

#[cfg(not(unix))]
fn sample_cpu_ms() -> (u64, u64) {
    (0, 0)
}

#[cfg(target_os = "macos")]
fn sample_disk_io() -> (u64, u64, u64) {
    // SAFETY: `libc::rusage_info_v4` is a plain C struct valid when zeroed;
    // macOS `proc_pid_rusage` takes `(rusage_info_t *)&info` for `RUSAGE_INFO_V4`.
    // nosemgrep: rust.lang.security.unsafe-usage.unsafe-usage -- plain C rusage_info_v4 struct zeroed for read-only proc_pid_rusage
    let mut info: libc::rusage_info_v4 = unsafe { std::mem::zeroed() };
    // nosemgrep: rust.lang.security.unsafe-usage.unsafe-usage -- read-only libc::proc_pid_rusage for self-PID benchmark metrics
    let rc = unsafe {
        libc::proc_pid_rusage(
            libc::getpid(),
            libc::RUSAGE_INFO_V4,
            (&raw mut info).cast::<libc::rusage_info_t>(),
        )
    };
    if rc != 0 {
        return (0, 0, 0);
    }
    (
        info.ri_diskio_bytesread,
        info.ri_diskio_byteswritten,
        info.ri_logical_writes,
    )
}

#[cfg(not(target_os = "macos"))]
fn sample_disk_io() -> (u64, u64, u64) {
    (0, 0, 0)
}

struct BenchRow {
    label: &'static str,
    wall_ms: u64,
    cpu_user_ms: u64,
    cpu_sys_ms: u64,
    rusage_bytes_read: u64,
    rusage_bytes_written: u64,
    logical_writes: u64,
    files_discovered: usize,
    files_cache_hit: usize,
    files_parsed: usize,
    logical_bytes_read: u64,
    parity_vs_full: String,
}

fn read_home_sessions(home: &Path, provider: Provider) -> Vec<ProjectedSession> {
    if !store_present(provider) {
        return Vec::new();
    }
    let path = home
        .join("telemetry")
        .join(provider.agent())
        .join(PROJECTION_FILE);
    let Ok(raw) = fs::read(&path) else {
        return Vec::new();
    };
    let Ok(value) = serde_json::from_slice::<Value>(&raw) else {
        return Vec::new();
    };
    serde_json::from_value(value["sessions"].clone()).unwrap_or_default()
}

#[derive(serde::Serialize)]
struct ExpectedProjection<'a> {
    schema: &'static str,
    sessions: &'a [ProjectedSession],
}

fn compare_parity(home: &Path, baseline: &BTreeMap<Provider, Vec<ProjectedSession>>) -> String {
    let mut diffs = Vec::new();
    for provider in Provider::ALL {
        let expected = baseline.get(&provider).map_or(&[][..], Vec::as_slice);
        if !store_present(provider) {
            if !expected.is_empty() {
                diffs.push(format!(
                    "{}(missing_store,full={})",
                    provider.agent(),
                    expected.len()
                ));
            }
            continue;
        }
        let path = home
            .join("telemetry")
            .join(provider.agent())
            .join(PROJECTION_FILE);
        let actual_raw = fs::read(&path).unwrap_or_default();
        let expected_raw = serde_json::to_vec(&ExpectedProjection {
            schema: "vibecrafted.ccusage-sessions.v1",
            sessions: expected,
        })
        .unwrap_or_default();
        if actual_raw != expected_raw {
            let actual = read_home_sessions(home, provider);
            diffs.push(format!(
                "{}(got={},full={},bytes_got={},bytes_full={})",
                provider.agent(),
                actual.len(),
                expected.len(),
                actual_raw.len(),
                expected_raw.len(),
            ));
        }
    }
    if diffs.is_empty() {
        "EXACT_MATCH".to_string()
    } else {
        format!("DIFF({})", diffs.join(","))
    }
}

fn summarize_stats(stats: &[ProviderCollectStats]) -> (usize, usize, usize, u64) {
    let mut discovered = 0_usize;
    let mut hits = 0_usize;
    let mut parsed = 0_usize;
    let mut bytes = 0_u64;
    for item in stats {
        discovered += item.files_discovered;
        hits += item.files_cache_hit;
        parsed += item.files_parsed;
        bytes = bytes.saturating_add(item.logical_bytes_read);
    }
    (discovered, hits, parsed, bytes)
}

fn measure_incremental(
    label: &'static str,
    home: &Path,
    baseline: &BTreeMap<Provider, Vec<ProjectedSession>>,
) -> (BenchRow, Vec<ProviderCollectStats>) {
    let before = ProcessSample::capture();
    let started = Instant::now();
    let report = collect_with_stats(home);
    let wall_ms = u64::try_from(started.elapsed().as_millis()).unwrap_or(u64::MAX);
    let delta = ProcessSample::capture().delta_since(before);
    let (files_discovered, files_cache_hit, files_parsed, logical_bytes_read) =
        summarize_stats(&report.stats);
    let parity_vs_full = compare_parity(home, baseline);

    let row = BenchRow {
        label,
        wall_ms,
        cpu_user_ms: delta.cpu_user_ms,
        cpu_sys_ms: delta.cpu_sys_ms,
        rusage_bytes_read: delta.rusage_bytes_read,
        rusage_bytes_written: delta.rusage_bytes_written,
        logical_writes: delta.logical_writes,
        files_discovered,
        files_cache_hit,
        files_parsed,
        logical_bytes_read,
        parity_vs_full,
    };
    (row, report.stats)
}

fn print_provider_breakdown(title: &str, stats: &[ProviderCollectStats]) {
    eprintln!("\n--- Per-provider breakdown: {title} ---");
    eprintln!(
        "{:<10} {:>8} {:>8} {:>8} {:>8} {:>14} {:>8} {:>8} {:>8}",
        "provider",
        "disc",
        "hit",
        "parsed",
        "volatile",
        "logical_read",
        "sess_wr",
        "cache_wr",
        "wall_ms"
    );
    for item in stats {
        eprintln!(
            "{:<10} {:>8} {:>8} {:>8} {:>8} {:>14} {:>8} {:>8} {:>8}",
            item.provider,
            item.files_discovered,
            item.files_cache_hit,
            item.files_parsed,
            item.files_volatile,
            item.logical_bytes_read,
            item.sessions_written,
            item.cache_written,
            item.wall_ms
        );
    }
}

#[test]
#[ignore = "benchmarks real host provider stores"]
fn benchmark_per_file_cache_vs_full_uncached() {
    let kept = std::env::var_os("VIBECRAFTED_BENCH_HOME");
    let home = kept.as_ref().map_or_else(
        || {
            Path::new(env!("CARGO_TARGET_TMPDIR"))
                .join(format!("ccusage-bench-{}", std::process::id()))
        },
        PathBuf::from,
    );
    fs::create_dir_all(&home).expect("bench home");
    clear_in_memory_cache(&home);

    // 1. Baseline full uncached scan (BEFORE).
    let before_full = ProcessSample::capture();
    let full_started = Instant::now();
    let mut baseline = BTreeMap::new();
    for provider in Provider::ALL {
        let sessions = collect_provider_full_uncached(provider)
            .unwrap_or_else(|err| panic!("full_uncached {} failed: {err}", provider.agent()));
        baseline.insert(provider, sessions);
    }
    let full_wall_ms = u64::try_from(full_started.elapsed().as_millis()).unwrap_or(u64::MAX);
    let full_delta = ProcessSample::capture().delta_since(before_full);

    // 2. Incremental runs (cold, warm 1, warm 2, after restart).
    let (cold_row, cold_stats) = measure_incremental("incremental_cold", &home, &baseline);
    let (warm1_row, warm1_stats) = measure_incremental("incremental_warm_1", &home, &baseline);
    let (warm2_row, _warm2_stats) = measure_incremental("incremental_warm_2", &home, &baseline);

    clear_in_memory_cache(&home);
    let (restart_row, restart_stats) =
        measure_incremental("incremental_after_restart", &home, &baseline);

    let full_row = BenchRow {
        label: "full_uncached",
        wall_ms: full_wall_ms,
        cpu_user_ms: full_delta.cpu_user_ms,
        cpu_sys_ms: full_delta.cpu_sys_ms,
        rusage_bytes_read: full_delta.rusage_bytes_read,
        rusage_bytes_written: full_delta.rusage_bytes_written,
        logical_writes: full_delta.logical_writes,
        files_discovered: cold_row.files_discovered,
        files_cache_hit: 0,
        files_parsed: cold_row.files_discovered,
        logical_bytes_read: cold_row.logical_bytes_read,
        parity_vs_full: "BASELINE".to_string(),
    };

    let rows = [full_row, cold_row, warm1_row, warm2_row, restart_row];
    eprintln!(
        "\n=== ccusage Per-File Cache Benchmark (home: {}) ===",
        home.display()
    );
    eprintln!(
        "{:<26} {:>8} {:>11} {:>10} {:>17} {:>20} {:>14} {:>8} {:>8} {:>8} {:>14}  parity_vs_full",
        "run",
        "wall_ms",
        "cpu_user_ms",
        "cpu_sys_ms",
        "rusage_bytes_read",
        "rusage_bytes_written",
        "logical_writes",
        "disc",
        "hit",
        "parsed",
        "logical_read"
    );
    for row in &rows {
        eprintln!(
            "{:<26} {:>8} {:>11} {:>10} {:>17} {:>20} {:>14} {:>8} {:>8} {:>8} {:>14}  {}",
            row.label,
            row.wall_ms,
            row.cpu_user_ms,
            row.cpu_sys_ms,
            row.rusage_bytes_read,
            row.rusage_bytes_written,
            row.logical_writes,
            row.files_discovered,
            row.files_cache_hit,
            row.files_parsed,
            row.logical_bytes_read,
            row.parity_vs_full
        );
    }

    print_provider_breakdown("incremental_cold", &cold_stats);
    print_provider_breakdown("incremental_warm_1", &warm1_stats);
    print_provider_breakdown("incremental_after_restart", &restart_stats);

    if kept.is_none() {
        clear_in_memory_cache(&home);
        fs::remove_dir_all(&home).ok();
    }
}
