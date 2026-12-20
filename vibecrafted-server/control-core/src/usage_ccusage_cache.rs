//! Per-file incremental cache for in-process `ccusage` provider adapters.
//!
//! Each provider stores one compressed cache file at
//! `<home>/telemetry/<agent>/ccusage-file-cache.v1.zst` backed by an in-memory
//! mirror keyed by `home`. Unchanged source files are verified with `stat`
//! alone (plus the 32-byte WAL header for active SQLite WAL files, deliberately
//! excluding `-shm` to avoid read-triggered self-invalidation).

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fmt;
use std::fs;
use std::io::{self, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock, PoisonError};
use std::time::{SystemTime, UNIX_EPOCH};

use ccusage_adapter_antigravity::AntigravityUsageEvent;
use ccusage_adapter_claude::ClaudeCachedFile;
use ccusage_adapter_codex::CodexCachedFile;
use ccusage_adapter_copilot::CopilotCachedFile;
use ccusage_adapter_grok::GrokCachedFile;
use ccusage_adapter_kimi::KimiCachedFile;
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use sha2::{Digest, Sha256};

pub const CACHE_FILE_NAME: &str = "ccusage-file-cache.v1.zst";
pub const CACHE_SCHEMA_VERSION: u32 = 1;
pub const CACHE_PARSER_VERSION: u32 = 1;

const RECENT_GRACE_SECS: i64 = 2;
const ZSTD_COMPRESSION_LEVEL: i32 = 3;
const MAX_CACHE_DECOMPRESSED_BYTES: u64 = 2 * 1024 * 1024 * 1024;
const MAX_CACHED_HOMES: usize = 64;

static TEMP_NONCE: AtomicU64 = AtomicU64::new(0);

/// Metadata fingerprint of a regular file.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct FileStamp {
    #[cfg(unix)]
    pub dev: u64,
    #[cfg(unix)]
    pub ino: u64,
    pub len: u64,
    pub mtime_sec: i64,
    pub mtime_nsec: i64,
    #[cfg(unix)]
    pub ctime_sec: i64,
    #[cfg(unix)]
    pub ctime_nsec: i64,
}

impl FileStamp {
    /// Captures a stamp from already-fetched file metadata.
    #[must_use]
    pub fn from_metadata(meta: &fs::Metadata) -> Self {
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            Self {
                dev: meta.dev(),
                ino: meta.ino(),
                len: meta.len(),
                mtime_sec: meta.mtime(),
                mtime_nsec: meta.mtime_nsec(),
                ctime_sec: meta.ctime(),
                ctime_nsec: meta.ctime_nsec(),
            }
        }
        #[cfg(not(unix))]
        {
            let (mtime_sec, mtime_nsec) = meta
                .modified()
                .ok()
                .map(system_time_to_sec_nsec)
                .unwrap_or((0, 0));
            Self {
                len: meta.len(),
                mtime_sec,
                mtime_nsec,
            }
        }
    }
}

/// Metadata fingerprint of a SQLite database plus its optional `-wal` file and
/// 32-byte WAL header. Deliberately ignores `-shm` so read-only queries never
/// invalidate the cache.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SqliteStamp {
    pub db: FileStamp,
    pub wal: Option<FileStamp>,
    pub wal_header: Option<[u8; 32]>,
}

/// Strategy for fingerprinting one source artifact before and after parsing.
pub trait SourceStamp: Clone + Eq + Serialize + DeserializeOwned {
    fn capture(path: &Path) -> io::Result<Self>;
    fn logical_bytes(&self) -> u64;
    fn is_recent(&self, now_sec: i64, grace_secs: i64) -> bool;
}

impl SourceStamp for FileStamp {
    fn capture(path: &Path) -> io::Result<Self> {
        let meta = fs::metadata(path)?;
        Ok(Self::from_metadata(&meta))
    }

    fn logical_bytes(&self) -> u64 {
        self.len
    }

    fn is_recent(&self, now_sec: i64, grace_secs: i64) -> bool {
        self.mtime_sec >= now_sec.saturating_sub(grace_secs)
    }
}

impl SourceStamp for SqliteStamp {
    fn capture(path: &Path) -> io::Result<Self> {
        let db = FileStamp::capture(path)?;
        let wal_path = wal_path_for(path);
        let (wal, wal_header) = match fs::metadata(&wal_path) {
            Err(error) if error.kind() == io::ErrorKind::NotFound => (None, None),
            Err(error) => return Err(error),
            Ok(wal_meta) => {
                let wal_stamp = FileStamp::from_metadata(&wal_meta);
                if wal_stamp.len >= 32 {
                    match read_wal_header(&wal_path) {
                        Ok(header) => (Some(wal_stamp), header),
                        Err(error) if error.kind() == io::ErrorKind::NotFound => (None, None),
                        Err(error) => return Err(error),
                    }
                } else {
                    (Some(wal_stamp), None)
                }
            }
        };
        Ok(Self {
            db,
            wal,
            wal_header,
        })
    }

    fn logical_bytes(&self) -> u64 {
        self.db
            .len
            .saturating_add(self.wal.as_ref().map_or(0, |wal| wal.len))
    }

    fn is_recent(&self, now_sec: i64, grace_secs: i64) -> bool {
        self.db.is_recent(now_sec, grace_secs)
            || self
                .wal
                .as_ref()
                .is_some_and(|wal| wal.is_recent(now_sec, grace_secs))
    }
}

/// Per-provider accounting for one collection cycle.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct ProviderCollectStats {
    pub provider: String,
    pub files_discovered: usize,
    pub files_cache_hit: usize,
    pub files_parsed: usize,
    pub files_removed: usize,
    pub files_volatile: usize,
    pub logical_bytes_read: u64,
    pub sessions_written: bool,
    pub cache_written: bool,
    pub wall_ms: u64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct CacheEntry<S, V> {
    pub stamp: S,
    pub value: V,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct CacheEnvelope<S, V> {
    pub schema_version: u32,
    pub parser_version: u32,
    pub entries: BTreeMap<String, CacheEntry<S, V>>,
}

#[derive(Serialize)]
struct CacheEnvelopeRef<'a, S, V> {
    schema_version: u32,
    parser_version: u32,
    entries: &'a BTreeMap<String, CacheEntry<S, V>>,
}

/// Outcome of refreshing a [`FileCacheStore`] against discovered source files.
pub enum RefreshOutcome<V> {
    /// Every discovered file matched its cached stamp, no files were removed,
    /// and the caller already holds an up-to-date projection for this generation.
    Unchanged,
    /// Full list of values in exact discovery order, plus whether the durable
    /// cache entries changed and must be persisted.
    Updated { values: Vec<V>, cache_dirty: bool },
}

/// Generic versioned per-file cache keyed by source path.
#[derive(Clone, Debug)]
pub struct FileCacheStore<S, V> {
    schema_version: u32,
    parser_version: u32,
    generation: u64,
    entries: BTreeMap<String, CacheEntry<S, V>>,
}

impl<S, V> FileCacheStore<S, V>
where
    S: SourceStamp,
    V: Clone + Serialize + DeserializeOwned,
{
    #[must_use]
    pub fn new(schema_version: u32, parser_version: u32) -> Self {
        Self {
            schema_version,
            parser_version,
            generation: 1,
            entries: BTreeMap::new(),
        }
    }

    #[must_use]
    pub fn generation(&self) -> u64 {
        self.generation
    }

    #[must_use]
    pub fn len(&self) -> usize {
        self.entries.len()
    }

    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    /// Loads a compressed cache file from disk. Missing, unreadable, corrupt,
    /// or version-mismatched files silently fall back to an empty cold store.
    /// The returned boolean is `true` when an existing on-disk file was corrupt
    /// or mismatched and should be replaced on save.
    #[must_use]
    pub fn load_from_disk(path: &Path, schema_version: u32, parser_version: u32) -> (Self, bool) {
        let file = match fs::File::open(path) {
            Ok(file) => file,
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                return (Self::new(schema_version, parser_version), false);
            }
            Err(_) => {
                return (Self::new(schema_version, parser_version), true);
            }
        };
        let Ok(decoder) = zstd::stream::read::Decoder::new(BufReader::new(file)) else {
            return (Self::new(schema_version, parser_version), true);
        };
        let limited = BufReader::new(decoder.take(MAX_CACHE_DECOMPRESSED_BYTES));
        let Ok(envelope) = serde_json::from_reader::<_, CacheEnvelope<S, V>>(limited) else {
            return (Self::new(schema_version, parser_version), true);
        };
        if envelope.schema_version != schema_version || envelope.parser_version != parser_version {
            return (Self::new(schema_version, parser_version), true);
        }
        (
            Self {
                schema_version,
                parser_version,
                generation: 1,
                entries: envelope.entries,
            },
            false,
        )
    }

    /// Compresses and writes the cache envelope atomically.
    pub fn save_to_disk(&self, dir: &Path, file_name: &str) -> bool {
        let envelope = CacheEnvelopeRef {
            schema_version: self.schema_version,
            parser_version: self.parser_version,
            entries: &self.entries,
        };
        let Ok(mut encoder) = zstd::stream::write::Encoder::new(Vec::new(), ZSTD_COMPRESSION_LEVEL)
        else {
            return false;
        };
        if serde_json::to_writer(&mut encoder, &envelope).is_err() {
            return false;
        }
        if encoder.flush().is_err() {
            return false;
        }
        let Ok(compressed) = encoder.finish() else {
            return false;
        };
        write_atomic(dir, file_name, &compressed)
    }

    /// Refreshes cached entries against `discovered`, preserving exact discovery
    /// order. When `can_short_circuit` is `true` and every discovered file is an
    /// exact cache hit with no removals, returns [`RefreshOutcome::Unchanged`]
    /// without cloning any cached values.
    pub fn refresh_or_unchanged<E, F>(
        &mut self,
        discovered: &[PathBuf],
        now_sec: i64,
        can_short_circuit: bool,
        mut parse: F,
        stats: &mut ProviderCollectStats,
    ) -> RefreshOutcome<V>
    where
        E: fmt::Display,
        F: FnMut(&Path) -> Result<V, E>,
    {
        stats.files_discovered = discovered.len();

        if can_short_circuit && discovered.len() == self.entries.len() {
            let mut seen = HashSet::with_capacity(discovered.len());
            let mut all_hit = true;
            for path in discovered {
                let key = path_key(path);
                let Ok(stamp) = S::capture(path) else {
                    all_hit = false;
                    break;
                };
                if !seen.insert(key.clone()) {
                    all_hit = false;
                    break;
                }
                if !self
                    .entries
                    .get(&key)
                    .is_some_and(|entry| entry.stamp == stamp)
                {
                    all_hit = false;
                    break;
                }
            }
            if all_hit && seen.len() == self.entries.len() {
                stats.files_cache_hit = discovered.len();
                return RefreshOutcome::Unchanged;
            }
        }

        let mut cache_dirty = false;
        let mut values = Vec::with_capacity(discovered.len());
        let mut active_keys = HashSet::with_capacity(discovered.len());

        for path in discovered {
            let key = path_key(path);
            let stat_before = match S::capture(path) {
                Ok(stamp) => stamp,
                Err(_) => continue,
            };
            active_keys.insert(key.clone());

            if let Some(entry) = self.entries.get(&key)
                && entry.stamp == stat_before
            {
                stats.files_cache_hit += 1;
                values.push(entry.value.clone());
                continue;
            }

            match self.parse_with_retry(path, &key, stat_before, now_sec, &mut parse, stats) {
                ParsedEntry::Stable { stamp, value } => {
                    self.entries.insert(
                        key,
                        CacheEntry {
                            stamp,
                            value: value.clone(),
                        },
                    );
                    cache_dirty = true;
                    values.push(value);
                }
                ParsedEntry::Volatile(value) => {
                    stats.files_volatile += 1;
                    if self.entries.remove(&key).is_some() {
                        cache_dirty = true;
                    }
                    values.push(value);
                }
                ParsedEntry::RetainedPrevious(value) => {
                    stats.files_volatile += 1;
                    values.push(value);
                }
                ParsedEntry::Vanished => {
                    active_keys.remove(&key);
                    if self.entries.remove(&key).is_some() {
                        cache_dirty = true;
                    }
                }
                ParsedEntry::Skipped => {
                    if self.entries.remove(&key).is_some() {
                        cache_dirty = true;
                    }
                }
            }
        }

        let before_gc = self.entries.len();
        self.entries.retain(|key, _| active_keys.contains(key));
        let removed = before_gc.saturating_sub(self.entries.len());
        if removed > 0 {
            stats.files_removed += removed;
            cache_dirty = true;
        }

        if cache_dirty || stats.files_parsed > 0 || stats.files_volatile > 0 {
            self.generation = self.generation.wrapping_add(1);
        }

        RefreshOutcome::Updated {
            values,
            cache_dirty,
        }
    }

    fn parse_with_retry<E, F>(
        &self,
        path: &Path,
        key: &str,
        stat_before: S,
        now_sec: i64,
        parse: &mut F,
        stats: &mut ProviderCollectStats,
    ) -> ParsedEntry<S, V>
    where
        E: fmt::Display,
        F: FnMut(&Path) -> Result<V, E>,
    {
        stats.files_parsed += 1;
        stats.logical_bytes_read = stats
            .logical_bytes_read
            .saturating_add(stat_before.logical_bytes());

        let first_value = match parse(path) {
            Ok(value) => value,
            Err(error) => return self.handle_parse_error(path, key, &error.to_string()),
        };

        match S::capture(path) {
            Ok(stat_after) if stat_after == stat_before => {
                if stat_after.is_recent(now_sec, RECENT_GRACE_SECS) {
                    ParsedEntry::Volatile(first_value)
                } else {
                    ParsedEntry::Stable {
                        stamp: stat_after,
                        value: first_value,
                    }
                }
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => ParsedEntry::Vanished,
            _ => {
                // Source changed during read — retry once before marking volatile.
                let stat_before2 = match S::capture(path) {
                    Ok(stamp) => stamp,
                    Err(error) if error.kind() == io::ErrorKind::NotFound => {
                        return ParsedEntry::Vanished;
                    }
                    Err(_) => return ParsedEntry::Volatile(first_value),
                };
                stats.files_parsed += 1;
                stats.logical_bytes_read = stats
                    .logical_bytes_read
                    .saturating_add(stat_before2.logical_bytes());
                let second_value = match parse(path) {
                    Ok(value) => value,
                    Err(_) => {
                        if matches!(
                            fs::symlink_metadata(path),
                            Err(error) if error.kind() == io::ErrorKind::NotFound
                        ) {
                            return ParsedEntry::Vanished;
                        }
                        return ParsedEntry::Volatile(first_value);
                    }
                };
                match S::capture(path) {
                    Ok(stat_after2)
                        if stat_after2 == stat_before2
                            && !stat_after2.is_recent(now_sec, RECENT_GRACE_SECS) =>
                    {
                        ParsedEntry::Stable {
                            stamp: stat_after2,
                            value: second_value,
                        }
                    }
                    Err(error) if error.kind() == io::ErrorKind::NotFound => ParsedEntry::Vanished,
                    _ => ParsedEntry::Volatile(second_value),
                }
            }
        }
    }

    fn handle_parse_error(&self, path: &Path, key: &str, message: &str) -> ParsedEntry<S, V> {
        if matches!(
            fs::symlink_metadata(path),
            Err(error) if error.kind() == io::ErrorKind::NotFound
        ) {
            return ParsedEntry::Vanished;
        }
        if is_transient_busy_error(message)
            && let Some(previous) = self.entries.get(key)
        {
            return ParsedEntry::RetainedPrevious(previous.value.clone());
        }
        ParsedEntry::Skipped
    }
}

enum ParsedEntry<S, V> {
    Stable { stamp: S, value: V },
    Volatile(V),
    RetainedPrevious(V),
    Vanished,
    Skipped,
}

#[derive(Clone)]
pub(crate) struct CachedProjection {
    pub generation: u64,
    pub disk_stamp: FileStamp,
    pub sha256: [u8; 32],
    pub bytes: Vec<u8>,
    pub session_count: usize,
}

#[derive(Default)]
pub(crate) struct HomeCacheState {
    pub claude: Option<FileCacheStore<FileStamp, ClaudeCachedFile>>,
    pub codex: Option<FileCacheStore<FileStamp, CodexCachedFile>>,
    pub grok: Option<FileCacheStore<FileStamp, GrokCachedFile>>,
    pub kimi: Option<FileCacheStore<FileStamp, KimiCachedFile>>,
    pub copilot: Option<FileCacheStore<FileStamp, CopilotCachedFile>>,
    pub agy: Option<FileCacheStore<SqliteStamp, Vec<AntigravityUsageEvent>>>,
    pub projections: HashMap<&'static str, CachedProjection>,
}

type HomeCacheMap = HashMap<PathBuf, Arc<Mutex<HomeCacheState>>>;

static IN_MEMORY_CACHES: OnceLock<Mutex<HomeCacheMap>> = OnceLock::new();

pub(crate) fn home_cache(home: &Path) -> Arc<Mutex<HomeCacheState>> {
    let mut map = IN_MEMORY_CACHES
        .get_or_init(Mutex::default)
        .lock()
        .unwrap_or_else(PoisonError::into_inner);
    if let Some(state) = map.get(home) {
        return Arc::clone(state);
    }
    if map.len() >= MAX_CACHED_HOMES
        && let Some(evict) = map
            .iter()
            .find(|(_, state)| Arc::strong_count(state) == 1)
            .map(|(path, _)| path.clone())
    {
        map.remove(&evict);
    }
    let state = Arc::new(Mutex::new(HomeCacheState::default()));
    map.insert(home.to_path_buf(), Arc::clone(&state));
    state
}

/// Drops the in-memory per-file cache and projection hashes for `home`,
/// forcing the next collection to reload `ccusage-file-cache.v1.zst` from disk
/// as after a process restart.
pub fn clear_in_memory_cache(home: &Path) {
    let mut map = IN_MEMORY_CACHES
        .get_or_init(Mutex::default)
        .lock()
        .unwrap_or_else(PoisonError::into_inner);
    map.remove(home);
}

#[must_use]
pub(crate) fn now_unix_sec() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .ok()
        .and_then(|duration| i64::try_from(duration.as_secs()).ok())
        .unwrap_or(0)
}

pub(crate) fn sha256_bytes(bytes: &[u8]) -> [u8; 32] {
    let mut out = [0_u8; 32];
    out.copy_from_slice(&Sha256::digest(bytes));
    out
}

pub(crate) fn write_atomic(dir: &Path, file_name: &str, bytes: &[u8]) -> bool {
    if fs::create_dir_all(dir).is_err() {
        return false;
    }
    let target = dir.join(file_name);
    let nonce = TEMP_NONCE.fetch_add(1, Ordering::Relaxed);
    let temporary = dir.join(format!(".{file_name}.{}.{nonce}.tmp", std::process::id()));
    if fs::write(&temporary, bytes).is_err() {
        return false;
    }
    if fs::rename(&temporary, &target).is_err() {
        let _ = fs::remove_file(&temporary);
        return false;
    }
    true
}

/// Writes `bytes` to `dir/file_name` atomically only when the on-disk file is
/// absent or differs from `bytes`. Returns `Ok((written, disk_stamp, sha256))`.
pub(crate) fn write_atomic_if_changed(
    dir: &Path,
    file_name: &str,
    bytes: &[u8],
    cached: Option<&CachedProjection>,
) -> Result<(bool, FileStamp, [u8; 32]), ()> {
    let target = dir.join(file_name);
    let digest = sha256_bytes(bytes);

    if let Some(previous) = cached
        && previous.sha256 == digest
        && let Ok(current_stamp) = FileStamp::capture(&target)
        && current_stamp == previous.disk_stamp
    {
        return Ok((false, current_stamp, digest));
    }

    if let Ok(existing) = fs::read(&target)
        && existing == bytes
        && let Ok(current_stamp) = FileStamp::capture(&target)
    {
        return Ok((false, current_stamp, digest));
    }

    if !write_atomic(dir, file_name, bytes) {
        return Err(());
    }
    let stamp = FileStamp::capture(&target).map_err(|_| ())?;
    Ok((true, stamp, digest))
}

fn wal_path_for(path: &Path) -> PathBuf {
    let mut os = path.as_os_str().to_os_string();
    os.push("-wal");
    PathBuf::from(os)
}

fn read_wal_header(wal_path: &Path) -> io::Result<Option<[u8; 32]>> {
    // nosemgrep: rust.actix.path-traversal.tainted-path.tainted-path -- local SQLite WAL sidecar from provider store discovery, not an HTTP path
    let mut file = fs::File::open(wal_path)?;
    let mut header = [0_u8; 32];
    match file.read_exact(&mut header) {
        Ok(()) => Ok(Some(header)),
        Err(error) if error.kind() == io::ErrorKind::UnexpectedEof => Ok(None),
        Err(error) => Err(error),
    }
}

fn is_transient_busy_error(message: &str) -> bool {
    let lower = message.to_ascii_lowercase();
    lower.contains("busy") || lower.contains("locked")
}

fn path_key(path: &Path) -> String {
    if let Some(text) = path.to_str() {
        return text.to_owned();
    }
    #[cfg(unix)]
    {
        use std::os::unix::ffi::OsStrExt;
        let mut out = String::from("\0raw:");
        for byte in path.as_os_str().as_bytes() {
            let _ = fmt::Write::write_fmt(&mut out, format_args!("{byte:02x}"));
        }
        out
    }
    #[cfg(not(unix))]
    {
        path.to_string_lossy().into_owned()
    }
}

#[cfg(not(unix))]
fn system_time_to_sec_nsec(time: SystemTime) -> (i64, i64) {
    match time.duration_since(UNIX_EPOCH) {
        Ok(duration) => (
            i64::try_from(duration.as_secs()).unwrap_or(i64::MAX),
            i64::from(duration.subsec_nanos()),
        ),
        Err(error) => {
            let duration = error.duration();
            let secs = i64::try_from(duration.as_secs()).unwrap_or(i64::MAX);
            (-secs, -i64::from(duration.subsec_nanos()))
        }
    }
}

#[cfg(test)]
mod tests {
    use std::time::Duration;

    use super::*;

    fn temp_dir(label: &str) -> PathBuf {
        let nonce = TEMP_NONCE.fetch_add(1, Ordering::Relaxed);
        // nosemgrep: rust.lang.security.temp-dir.temp-dir -- test scratch under a name unique to this process
        let dir = std::env::temp_dir().join(format!(
            "vc-cache-unit-{label}-{}-{nonce}",
            std::process::id()
        ));
        fs::create_dir_all(&dir).expect("temp dir");
        dir
    }

    fn age_file(path: &Path, secs_ago: u64) {
        let past = SystemTime::now() - Duration::from_secs(secs_ago);
        fs::File::options()
            .write(true)
            .open(path)
            .expect("open")
            .set_modified(past)
            .expect("set mtime");
    }

    #[test]
    fn sqlite_stamp_reads_wal_header_only_when_wal_has_32_bytes_and_ignores_shm() {
        let dir = temp_dir("sqlite-stamp");
        let db = dir.join("session.db");
        let wal = dir.join("session.db-wal");
        let shm = dir.join("session.db-shm");
        fs::write(&db, b"sqlite-main-bytes").unwrap();

        let no_wal = SqliteStamp::capture(&db).unwrap();
        assert!(no_wal.wal.is_none());
        assert!(no_wal.wal_header.is_none());

        fs::write(&shm, b"shm-noise-1").unwrap();
        let with_shm = SqliteStamp::capture(&db).unwrap();
        assert_eq!(no_wal, with_shm, "-shm must not affect SqliteStamp");

        fs::write(&wal, b"short").unwrap();
        let short_wal = SqliteStamp::capture(&db).unwrap();
        assert!(short_wal.wal.is_some());
        assert!(short_wal.wal_header.is_none());

        let header = [0x42_u8; 32];
        let mut wal_bytes = header.to_vec();
        wal_bytes.extend_from_slice(b"frame-payload");
        fs::write(&wal, &wal_bytes).unwrap();
        let full_wal = SqliteStamp::capture(&db).unwrap();
        assert_eq!(full_wal.wal_header, Some(header));
        assert_eq!(
            full_wal.logical_bytes(),
            b"sqlite-main-bytes".len() as u64 + wal_bytes.len() as u64
        );

        fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn store_recovers_cleanly_from_corrupt_and_mismatched_cache_files() {
        let dir = temp_dir("corrupt");
        let cache_path = dir.join(CACHE_FILE_NAME);

        fs::write(&cache_path, b"not-zstd-bytes").unwrap();
        let (store, corrupt) =
            FileCacheStore::<FileStamp, String>::load_from_disk(&cache_path, 1, 1);
        assert!(store.is_empty());
        assert!(corrupt);

        let wrong_version = CacheEnvelope::<FileStamp, String> {
            schema_version: 99,
            parser_version: 1,
            entries: BTreeMap::new(),
        };
        let encoded = zstd::stream::encode_all(
            serde_json::to_vec(&wrong_version).unwrap().as_slice(),
            ZSTD_COMPRESSION_LEVEL,
        )
        .unwrap();
        fs::write(&cache_path, encoded).unwrap();
        let (store, corrupt) =
            FileCacheStore::<FileStamp, String>::load_from_disk(&cache_path, 1, 1);
        assert!(store.is_empty());
        assert!(corrupt);

        fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn recent_file_is_volatile_and_aged_file_becomes_stable_then_gc_removes_deleted() {
        let dir = temp_dir("lifecycle");
        let file = dir.join("one.jsonl");
        fs::write(&file, b"payload-1").unwrap();

        let mut store = FileCacheStore::<FileStamp, String>::new(1, 1);
        let mut stats = ProviderCollectStats::default();
        let now = now_unix_sec();
        let outcome = store.refresh_or_unchanged(
            std::slice::from_ref(&file),
            now,
            false,
            |p| fs::read_to_string(p),
            &mut stats,
        );
        match outcome {
            RefreshOutcome::Updated {
                values,
                cache_dirty,
            } => {
                assert_eq!(values, vec!["payload-1".to_string()]);
                assert!(!cache_dirty);
            }
            RefreshOutcome::Unchanged => panic!("expected updated"),
        }
        assert_eq!(stats.files_parsed, 1);
        assert_eq!(stats.files_volatile, 1);
        assert!(store.is_empty());

        age_file(&file, 60);
        let mut stats2 = ProviderCollectStats::default();
        let outcome2 = store.refresh_or_unchanged(
            std::slice::from_ref(&file),
            now,
            false,
            |p| fs::read_to_string(p),
            &mut stats2,
        );
        match outcome2 {
            RefreshOutcome::Updated {
                values,
                cache_dirty,
            } => {
                assert_eq!(values, vec!["payload-1".to_string()]);
                assert!(cache_dirty);
            }
            RefreshOutcome::Unchanged => panic!("expected updated"),
        }
        assert_eq!(stats2.files_parsed, 1);
        assert_eq!(stats2.files_volatile, 0);
        assert_eq!(store.len(), 1);

        let mut stats3 = ProviderCollectStats::default();
        let outcome3 = store.refresh_or_unchanged(
            std::slice::from_ref(&file),
            now,
            true,
            |_| -> io::Result<String> { panic!("must not parse on cache hit") },
            &mut stats3,
        );
        assert!(matches!(outcome3, RefreshOutcome::Unchanged));
        assert_eq!(stats3.files_cache_hit, 1);
        assert_eq!(stats3.files_parsed, 0);

        fs::remove_file(&file).unwrap();
        let mut stats4 = ProviderCollectStats::default();
        let outcome4 = store.refresh_or_unchanged(
            &[],
            now,
            true,
            |p| fs::read_to_string(p),
            &mut stats4,
        );
        match outcome4 {
            RefreshOutcome::Updated {
                values,
                cache_dirty,
            } => {
                assert!(values.is_empty());
                assert!(cache_dirty);
            }
            RefreshOutcome::Unchanged => panic!("expected updated on GC"),
        }
        assert_eq!(stats4.files_removed, 1);
        assert!(store.is_empty());

        fs::remove_dir_all(dir).ok();
    }
}
