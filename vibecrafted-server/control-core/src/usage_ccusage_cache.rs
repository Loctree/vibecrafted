//! Per-file incremental sharded cache for in-process `ccusage` provider adapters.
//!
//! Each provider stores up to [`SHARD_COUNT`] (128) compressed hash-bucket
//! shards under `<home>/telemetry/<agent>/ccusage-file-cache.v2/shard-XX.zst`,
//! backed by an in-memory stamp index keyed by `home`. Only shards touched by
//! mutations or garbage collection are re-encoded and atomically replaced,
//! streaming directly through `zstd::stream::write::Encoder` into a temporary
//! file without buffering compressed payloads in RAM or cloning cached values
//! during reduction.
//!
//! Unchanged source files are verified with `stat` alone (plus the 32-byte WAL
//! header for active SQLite WAL files, deliberately excluding `-shm` to avoid
//! read-triggered self-invalidation).

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fmt;
use std::fs;
use std::io::{self, BufReader, BufWriter, Read, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock, PoisonError};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize, de::DeserializeOwned};
use sha2::{Digest, Sha256};

pub const CACHE_DIR_NAME: &str = "ccusage-file-cache.v2";
pub const LEGACY_CACHE_FILE_NAME: &str = "ccusage-file-cache.v1.zst";
pub const SHARD_COUNT: usize = 128;
pub const CACHE_SCHEMA_VERSION: u32 = 2;
pub const CACHE_PARSER_VERSION: u32 = 1;

const RECENT_GRACE_SECS: i64 = 2;
const ZSTD_COMPRESSION_LEVEL: i32 = 3;
const MAX_SHARD_DECOMPRESSED_BYTES: u64 = 256 * 1024 * 1024;
const MAX_CACHED_HOMES: usize = 64;

static TEMP_NONCE: AtomicU64 = AtomicU64::new(0);

/// Deterministic 64-bit FNV-1a bucket in `0..SHARD_COUNT` (`0x00..=0x7f`).
/// Stable across process restarts, architectures, and Rust versions.
#[must_use]
pub fn shard_index(key: &str) -> u8 {
    const FNV_OFFSET_BASIS: u64 = 0xcbf2_9ce4_8422_2325;
    const FNV_PRIME: u64 = 0x0100_0000_01b3;
    let mut hash = FNV_OFFSET_BASIS;
    for &byte in key.as_bytes() {
        hash ^= u64::from(byte);
        hash = hash.wrapping_mul(FNV_PRIME);
    }
    let mixed = hash ^ (hash >> 32) ^ (hash >> 16);
    (mixed as u8) & 0x7f
}

/// Canonical filename for shard `0x00..=0x7f`.
#[must_use]
pub fn shard_file_name(shard: u8) -> String {
    format!("shard-{shard:02x}.zst")
}

/// Canonical cache key for a source path (identical to the key stored in shards).
#[must_use]
pub fn path_cache_key(path: &Path) -> String {
    path_key(path)
}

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

/// SQLite metadata excludes ctime so provenance and xattr changes are harmless.
/// Older v2 shards may contain extra ctime fields, which serde ignores.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SqliteFileStamp {
    #[cfg(unix)]
    pub dev: u64,
    #[cfg(unix)]
    pub ino: u64,
    pub len: u64,
    pub mtime_sec: i64,
    pub mtime_nsec: i64,
}

impl SqliteFileStamp {
    #[must_use]
    pub fn from_metadata(meta: &fs::Metadata) -> Self {
        let stamp = FileStamp::from_metadata(meta);
        Self {
            #[cfg(unix)]
            dev: stamp.dev,
            #[cfg(unix)]
            ino: stamp.ino,
            len: stamp.len,
            mtime_sec: stamp.mtime_sec,
            mtime_nsec: stamp.mtime_nsec,
        }
    }

    pub fn capture(path: &Path) -> io::Result<Self> {
        Ok(Self::from_metadata(&fs::metadata(path)?))
    }

    #[must_use]
    pub fn is_recent(&self, now_sec: i64, grace_secs: i64) -> bool {
        self.mtime_sec >= now_sec.saturating_sub(grace_secs)
    }
}

/// Metadata fingerprint of a SQLite database plus its optional `-wal` file and
/// 32-byte WAL header. Deliberately ignores `-shm` so read-only queries never
/// invalidate the cache.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SqliteStamp {
    pub db: SqliteFileStamp,
    pub wal: Option<SqliteFileStamp>,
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
        let db = SqliteFileStamp::capture(path)?;
        let wal_path = wal_path_for(path);
        let (wal, wal_header) = match fs::metadata(&wal_path) {
            Err(error) if error.kind() == io::ErrorKind::NotFound => (None, None),
            Err(error) => return Err(error),
            Ok(wal_meta) => {
                let wal_stamp = SqliteFileStamp::from_metadata(&wal_meta);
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
    pub shards_written: usize,
    pub shards_removed: usize,
    pub cache_bytes_written: u64,
    pub projection_bytes_written: u64,
    pub discover_ms: u64,
    pub parse_ms: u64,
    pub cache_save_ms: u64,
    pub reduce_ms: u64,
    pub wall_ms: u64,
}

/// Accounting returned by [`FileCacheStore::save_dirty_shards`].
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct SaveShardStats {
    pub shards_written: usize,
    pub shards_removed: usize,
    pub bytes_written: u64,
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

enum ValueSlot {
    Cached { shard: usize, key: String },
    Volatile(usize),
}

/// Zero-copy plan referencing values inside a [`FileCacheStore`] plus any
/// freshly parsed volatile values for the current cycle.
pub struct RefreshedValues<V> {
    slots: Vec<ValueSlot>,
    volatile_values: Vec<V>,
}

/// Outcome of refreshing a [`FileCacheStore`] against discovered source files.
pub enum RefreshPlan<V> {
    /// Every discovered file matched its cached stamp, no files were removed,
    /// no volatile files affected the previous projection, and no shards are
    /// dirty on disk.
    Unchanged,
    /// Store was refreshed in place; call [`FileCacheStore::save_dirty_shards`]
    /// (if needed) and [`FileCacheStore::resolve_refs`] to borrow values in
    /// exact discovery order without cloning cached records.
    Updated(RefreshedValues<V>),
}

/// Generic versioned 128-shard per-file cache keyed by source path.
#[derive(Clone, Debug)]
pub struct FileCacheStore<S, V> {
    schema_version: u32,
    parser_version: u32,
    generation: u64,
    shards: Vec<BTreeMap<String, CacheEntry<S, V>>>,
    dirty_shards: [bool; SHARD_COUNT],
    projection_includes_volatile: bool,
}

#[derive(Clone, Debug)]
pub(crate) struct StampIndex<S> {
    pub generation: u64,
    pub stamps: HashMap<String, S>,
    pub projection_includes_volatile: bool,
}

impl<S: SourceStamp> StampIndex<S> {
    pub(crate) fn from_store<V>(store: &FileCacheStore<S, V>) -> Self {
        Self {
            generation: store.generation,
            stamps: store
                .shards
                .iter()
                .flatten()
                .map(|(key, entry)| (key.clone(), entry.stamp.clone()))
                .collect(),
            projection_includes_volatile: store.projection_includes_volatile,
        }
    }

    pub(crate) fn matches_discovered(&self, discovered: &[PathBuf]) -> bool {
        if self.projection_includes_volatile || discovered.len() != self.stamps.len() {
            return false;
        }
        let mut seen = HashSet::with_capacity(discovered.len());
        for path in discovered {
            let key = path_key(path);
            let Ok(stamp) = S::capture(path) else {
                return false;
            };
            if self.stamps.get(&key) != Some(&stamp) || !seen.insert(key) {
                return false;
            }
        }
        seen.len() == self.stamps.len()
    }
}

impl<S, V> FileCacheStore<S, V>
where
    S: SourceStamp,
    V: Serialize + DeserializeOwned,
{
    #[must_use]
    pub fn new(schema_version: u32, parser_version: u32) -> Self {
        Self {
            schema_version,
            parser_version,
            generation: 1,
            shards: (0..SHARD_COUNT).map(|_| BTreeMap::new()).collect(),
            dirty_shards: [false; SHARD_COUNT],
            projection_includes_volatile: false,
        }
    }

    #[must_use]
    pub fn generation(&self) -> u64 {
        self.generation
    }

    pub(crate) fn set_generation(&mut self, generation: u64) {
        self.generation = generation;
    }

    pub(crate) fn set_projection_includes_volatile(&mut self, volatile: bool) {
        self.projection_includes_volatile = volatile;
    }

    #[must_use]
    pub fn len(&self) -> usize {
        self.shards.iter().map(BTreeMap::len).sum()
    }

    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.shards.iter().all(BTreeMap::is_empty)
    }

    #[must_use]
    pub fn has_dirty_shards(&self) -> bool {
        self.dirty_shards.iter().any(|&dirty| dirty)
    }

    #[must_use]
    pub fn dirty_shard_count(&self) -> usize {
        self.dirty_shards.iter().filter(|&&dirty| dirty).count()
    }

    /// Loads all valid shards from `shard_dir` (`<telemetry>/<agent>/ccusage-file-cache.v2`).
    ///
    /// Missing directories return an empty clean store. Corrupt or
    /// version-mismatched individual shards are isolated and marked dirty so
    /// only those buckets are re-parsed and rewritten, while healthy shards
    /// remain intact.
    #[must_use]
    pub fn load_from_disk(
        shard_dir: &Path,
        schema_version: u32,
        parser_version: u32,
    ) -> (Self, bool) {
        let mut store = Self::new(schema_version, parser_version);
        let entries = match fs::read_dir(shard_dir) {
            Ok(entries) => entries,
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                return (store, false);
            }
            Err(_) => {
                return (store, true);
            }
        };

        let mut any_corrupt = false;
        for entry in entries {
            let Ok(entry) = entry else {
                any_corrupt = true;
                continue;
            };
            let file_name = entry.file_name();
            let Some(name_str) = file_name.to_str() else {
                continue;
            };
            let Some(shard_idx) = parse_shard_index(name_str) else {
                continue;
            };

            let path = entry.path();
            match load_shard_file::<S, V>(&path, schema_version, parser_version) {
                Ok(shard_entries) => {
                    for (key, cache_entry) in shard_entries {
                        let expected_idx = usize::from(shard_index(&key));
                        if expected_idx != shard_idx {
                            store.dirty_shards[shard_idx] = true;
                            store.dirty_shards[expected_idx] = true;
                            any_corrupt = true;
                        }
                        store.shards[expected_idx].insert(key, cache_entry);
                    }
                }
                Err(()) => {
                    store.dirty_shards[shard_idx] = true;
                    any_corrupt = true;
                }
            }
        }

        (store, any_corrupt)
    }

    /// Streams only dirty shards to disk atomically under
    /// `parent_dir/ccusage-file-cache.v2/shard-XX.zst`.
    ///
    /// Empty dirty shards have their on-disk file removed. Once all dirty
    /// shards persist cleanly, any legacy monolithic `ccusage-file-cache.v1.zst`
    /// file in `parent_dir` is removed.
    pub fn save_dirty_shards(&mut self, parent_dir: &Path) -> io::Result<SaveShardStats> {
        if !self.has_dirty_shards() {
            return Ok(SaveShardStats::default());
        }

        let stats = self.write_dirty_shards(parent_dir)?;
        let _ = fs::remove_file(parent_dir.join(LEGACY_CACHE_FILE_NAME));
        Ok(stats)
    }

    fn write_dirty_shards(&mut self, parent_dir: &Path) -> io::Result<SaveShardStats> {
        let shard_dir = parent_dir.join(CACHE_DIR_NAME);
        let needs_dir =
            (0..SHARD_COUNT).any(|idx| self.dirty_shards[idx] && !self.shards[idx].is_empty());
        if needs_dir {
            if let Ok(meta) = fs::symlink_metadata(&shard_dir)
                && !meta.is_dir()
            {
                fs::remove_file(&shard_dir)?;
            }
            fs::create_dir_all(&shard_dir)?;
        }

        let mut stats = SaveShardStats::default();
        for idx in 0..SHARD_COUNT {
            if !self.dirty_shards[idx] {
                continue;
            }
            let shard_byte =
                u8::try_from(idx).map_err(|_| io::Error::other("shard index exceeds u8 range"))?;
            let file_name = shard_file_name(shard_byte);
            if self.shards[idx].is_empty() {
                let target = shard_dir.join(&file_name);
                match fs::remove_file(&target) {
                    Ok(()) => {
                        stats.shards_removed += 1;
                        self.dirty_shards[idx] = false;
                    }
                    Err(error) if error.kind() == io::ErrorKind::NotFound => {
                        self.dirty_shards[idx] = false;
                    }
                    Err(error) => return Err(error),
                }
            } else {
                let envelope = CacheEnvelopeRef {
                    schema_version: self.schema_version,
                    parser_version: self.parser_version,
                    entries: &self.shards[idx],
                };
                let bytes = write_shard_streaming(&shard_dir, shard_byte, &envelope)?;
                stats.shards_written += 1;
                stats.bytes_written = stats.bytes_written.saturating_add(bytes);
                self.dirty_shards[idx] = false;
            }
        }

        Ok(stats)
    }

    /// Refreshes cached entries in place against `discovered`, preserving exact
    /// discovery order without cloning cached values.
    ///
    /// - When `can_short_circuit` is `true`, no shards are dirty, the previous
    ///   projection did not depend on volatile files, and every discovered file
    ///   is an exact cache hit with no removals, returns [`RefreshPlan::Unchanged`].
    /// - When a file is [`ParsedEntry::Volatile`], its fresh value is kept for
    ///   the current cycle's reduction without evicting any previous stable
    ///   entry or marking its shard dirty.
    pub fn refresh_in_place<E, F>(
        &mut self,
        discovered: &[PathBuf],
        now_sec: i64,
        can_short_circuit: bool,
        mut parse: F,
        stats: &mut ProviderCollectStats,
    ) -> RefreshPlan<V>
    where
        E: fmt::Display,
        F: FnMut(&Path) -> Result<V, E>,
    {
        stats.files_discovered = discovered.len();

        let total_cached = self.len();
        let allow_short_circuit =
            can_short_circuit && !self.projection_includes_volatile && !self.has_dirty_shards();

        if allow_short_circuit && discovered.len() == total_cached {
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
                let shard = usize::from(shard_index(&key));
                if !self.shards[shard]
                    .get(&key)
                    .is_some_and(|entry| entry.stamp == stamp)
                {
                    all_hit = false;
                    break;
                }
            }
            if all_hit && seen.len() == total_cached {
                stats.files_cache_hit = discovered.len();
                return RefreshPlan::Unchanged;
            }
        }

        let mut slots = Vec::with_capacity(discovered.len());
        let mut volatile_values = Vec::new();
        let mut active_keys = HashSet::with_capacity(discovered.len());
        let mut parse_elapsed = Duration::ZERO;

        for path in discovered {
            let key = path_key(path);
            let stat_before = match S::capture(path) {
                Ok(stamp) => stamp,
                Err(_) => continue,
            };
            active_keys.insert(key.clone());
            let shard = usize::from(shard_index(&key));

            if self.shards[shard]
                .get(&key)
                .is_some_and(|entry| entry.stamp == stat_before)
            {
                stats.files_cache_hit += 1;
                slots.push(ValueSlot::Cached { shard, key });
                continue;
            }

            match self.parse_with_retry(
                ParseTarget {
                    path,
                    shard,
                    key: &key,
                    stat_before,
                    now_sec,
                },
                &mut |path, _| parse(path),
                stats,
                &mut parse_elapsed,
            ) {
                ParsedEntry::Stable { stamp, value } => {
                    self.shards[shard].insert(key.clone(), CacheEntry { stamp, value });
                    self.dirty_shards[shard] = true;
                    slots.push(ValueSlot::Cached { shard, key });
                }
                ParsedEntry::Volatile(value) => {
                    stats.files_volatile += 1;
                    // Deliberately retain any prior stable entry in `self.shards`
                    // without marking the shard dirty: this cycle reduces with
                    // `value` for byte-for-byte parity while avoiding a double
                    // disk rewrite on volatile -> settled transitions.
                    let volatile_idx = volatile_values.len();
                    volatile_values.push(value);
                    slots.push(ValueSlot::Volatile(volatile_idx));
                }
                ParsedEntry::RetainedPrevious => {
                    stats.files_volatile += 1;
                    slots.push(ValueSlot::Cached { shard, key });
                }
                ParsedEntry::Vanished => {
                    active_keys.remove(&key);
                    if self.shards[shard].remove(&key).is_some() {
                        self.dirty_shards[shard] = true;
                    }
                }
                ParsedEntry::Skipped => {
                    if self.shards[shard].remove(&key).is_some() {
                        self.dirty_shards[shard] = true;
                    }
                }
            }
        }

        for (idx, shard) in self.shards.iter_mut().enumerate() {
            let before_gc = shard.len();
            shard.retain(|key, _| active_keys.contains(key));
            let removed = before_gc.saturating_sub(shard.len());
            if removed > 0 {
                stats.files_removed += removed;
                self.dirty_shards[idx] = true;
            }
        }

        stats.parse_ms = u64::try_from(parse_elapsed.as_millis()).unwrap_or(u64::MAX);
        let was_volatile = self.projection_includes_volatile;
        self.projection_includes_volatile = stats.files_volatile > 0;

        if self.has_dirty_shards()
            || stats.files_parsed > 0
            || stats.files_volatile > 0
            || was_volatile
        {
            self.generation = self.generation.wrapping_add(1);
        }

        RefreshPlan::Updated(RefreshedValues {
            slots,
            volatile_values,
        })
    }

    /// Borrows all values referenced by `refreshed` in exact discovery order
    /// without cloning any cached records.
    #[must_use]
    pub fn resolve_refs<'a>(&'a self, refreshed: &'a RefreshedValues<V>) -> Vec<&'a V> {
        let mut refs = Vec::with_capacity(refreshed.slots.len());
        for slot in &refreshed.slots {
            match slot {
                ValueSlot::Cached { shard, key } => {
                    if let Some(entry) = self.shards[*shard].get(key) {
                        refs.push(&entry.value);
                    }
                }
                ValueSlot::Volatile(idx) => {
                    if let Some(value) = refreshed.volatile_values.get(*idx) {
                        refs.push(value);
                    }
                }
            }
        }
        refs
    }

    fn parse_with_retry<E, F>(
        &self,
        target: ParseTarget<'_, S>,
        parse: &mut F,
        stats: &mut ProviderCollectStats,
        parse_elapsed: &mut Duration,
    ) -> ParsedEntry<S, V>
    where
        E: fmt::Display,
        F: FnMut(&Path, &S) -> Result<V, E>,
    {
        let ParseTarget {
            path,
            shard,
            key,
            stat_before,
            now_sec,
        } = target;
        stats.files_parsed += 1;
        stats.logical_bytes_read = stats
            .logical_bytes_read
            .saturating_add(stat_before.logical_bytes());

        let parse_started = Instant::now();
        let first_res = parse(path, &stat_before);
        *parse_elapsed = parse_elapsed.saturating_add(parse_started.elapsed());

        let first_value = match first_res {
            Ok(value) => value,
            Err(error) => return self.handle_parse_error(path, shard, key, &error.to_string()),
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

                let parse_started2 = Instant::now();
                let second_res = parse(path, &stat_before2);
                *parse_elapsed = parse_elapsed.saturating_add(parse_started2.elapsed());

                let second_value = match second_res {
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

    fn handle_parse_error(
        &self,
        path: &Path,
        shard: usize,
        key: &str,
        message: &str,
    ) -> ParsedEntry<S, V> {
        if matches!(
            fs::symlink_metadata(path),
            Err(error) if error.kind() == io::ErrorKind::NotFound
        ) {
            return ParsedEntry::Vanished;
        }
        if is_transient_busy_error(message) && self.shards[shard].contains_key(key) {
            return ParsedEntry::RetainedPrevious;
        }
        ParsedEntry::Skipped
    }
}

pub(crate) struct StreamingRefreshConfig<'a> {
    pub parent_dir: &'a Path,
    pub schema_version: u32,
    pub parser_version: u32,
    pub prev_generation: u64,
    pub prev_projection_includes_volatile: bool,
}

pub(crate) struct StreamingRefreshOutcome<S> {
    pub stamp_index: StampIndex<S>,
    pub any_volatile: bool,
}

/// Only one bucket of the store is populated at a time. Persist it before
/// handing its values to the reducer so no cached payload needs cloning.
pub(crate) fn refresh_shards_streaming<S, V, E, Parse, Visit>(
    config: StreamingRefreshConfig<'_>,
    discovered: &[PathBuf],
    stats: &mut ProviderCollectStats,
    parse: Parse,
    mut visit: Visit,
) -> io::Result<StreamingRefreshOutcome<S>>
where
    S: SourceStamp,
    V: Serialize + DeserializeOwned,
    E: fmt::Display,
    Parse: FnMut(&Path, Option<(&S, &V)>, &S) -> Result<V, E>,
    Visit: FnMut(usize, V),
{
    refresh_shards_streaming_with_meta(config, discovered, stats, parse, |_, order, _, _, value| {
        visit(order as usize, value);
    })
}

pub(crate) fn load_shard_entries<S: DeserializeOwned, V: DeserializeOwned>(
    shard_dir: &Path,
    shard: usize,
    schema_version: u32,
    parser_version: u32,
) -> HashMap<String, CacheEntry<S, V>> {
    let path = shard_dir.join(shard_file_name(shard as u8));
    load_shard_file::<S, V>(&path, schema_version, parser_version)
        .unwrap_or_default()
        .into_iter()
        .filter(|(key, _)| usize::from(shard_index(key)) == shard)
        .collect()
}

pub(crate) fn refresh_shards_streaming_with_meta<S, V, E, Parse, Visit>(
    config: StreamingRefreshConfig<'_>,
    discovered: &[PathBuf],
    stats: &mut ProviderCollectStats,
    parse: Parse,
    visit: Visit,
) -> io::Result<StreamingRefreshOutcome<S>>
where
    S: SourceStamp,
    V: Serialize + DeserializeOwned,
    E: fmt::Display,
    Parse: FnMut(&Path, Option<(&S, &V)>, &S) -> Result<V, E>,
    Visit: FnMut(usize, u32, &str, bool, V),
{
    refresh_shards_streaming_selected(config, discovered, stats, parse, visit, None)
}

/// Refresh a subset of shards while retaining the other stamps from the last
/// successful projection. The caller must determine the complete shard set.
pub(crate) fn refresh_shards_streaming_selected<S, V, E, Parse, Visit>(
    config: StreamingRefreshConfig<'_>,
    discovered: &[PathBuf],
    stats: &mut ProviderCollectStats,
    mut parse: Parse,
    mut visit: Visit,
    selected: Option<(&[bool; SHARD_COUNT], &StampIndex<S>)>,
) -> io::Result<StreamingRefreshOutcome<S>>
where
    S: SourceStamp,
    V: Serialize + DeserializeOwned,
    E: fmt::Display,
    Parse: FnMut(&Path, Option<(&S, &V)>, &S) -> Result<V, E>,
    Visit: FnMut(usize, u32, &str, bool, V),
{
    let StreamingRefreshConfig {
        parent_dir,
        schema_version,
        parser_version,
        prev_generation,
        prev_projection_includes_volatile,
    } = config;
    let shard_dir = parent_dir.join(CACHE_DIR_NAME);
    if let Ok(meta) = fs::symlink_metadata(&shard_dir)
        && !meta.is_dir()
    {
        fs::remove_file(&shard_dir)?;
    }
    let mut buckets = vec![Vec::new(); SHARD_COUNT];
    for (order, path) in discovered.iter().enumerate() {
        let key = path_key(path);
        buckets[usize::from(shard_index(&key))].push((order, path.as_path(), key));
    }
    stats.files_discovered = discovered.len();
    let mut stamps = selected.map_or_else(
        || HashMap::with_capacity(discovered.len()),
        |(shards, previous)| {
            previous
                .stamps
                .iter()
                .filter(|(key, _)| !shards[usize::from(shard_index(key))])
                .map(|(key, stamp)| (key.clone(), stamp.clone()))
                .collect()
        },
    );
    let mut store = FileCacheStore::<S, V>::new(schema_version, parser_version);
    let mut parse_elapsed = Duration::ZERO;
    let mut save_elapsed = Duration::ZERO;
    let mut reduce_elapsed = Duration::ZERO;
    let mut any_dirty = false;
    let now_sec = now_unix_sec();
    for (shard, bucket) in buckets.into_iter().enumerate() {
        if selected.is_some_and(|(shards, _)| !shards[shard]) {
            stats.files_cache_hit += bucket.len();
            continue;
        }
        let shard_path = shard_dir.join(shard_file_name(shard as u8));
        let exists = shard_path.exists();
        if bucket.is_empty() && !exists {
            continue;
        }
        if exists {
            match load_shard_file::<S, V>(&shard_path, schema_version, parser_version) {
                Ok(mut entries) => {
                    let before = entries.len();
                    entries.retain(|key, _| usize::from(shard_index(key)) == shard);
                    store.dirty_shards[shard] = entries.len() != before;
                    store.shards[shard] = entries;
                }
                Err(()) => store.dirty_shards[shard] = true,
            }
        }
        let mut active_keys = HashSet::with_capacity(bucket.len());
        let mut slots = Vec::with_capacity(bucket.len());
        let mut volatile_values = Vec::new();
        for (order, path, key) in bucket {
            let Ok(stat_before) = S::capture(path) else {
                continue;
            };
            active_keys.insert(key.clone());
            let previous = store.shards[shard].get(&key);
            if previous.is_some_and(|entry| entry.stamp == stat_before) {
                stats.files_cache_hit += 1;
                slots.push((order, false, ValueSlot::Cached { shard, key }));
                continue;
            }
            let prev = previous.map(|entry| (&entry.stamp, &entry.value));
            let result = store.parse_with_retry(
                ParseTarget {
                    path,
                    shard,
                    key: &key,
                    stat_before,
                    now_sec,
                },
                &mut |path, stamp| parse(path, prev, stamp),
                stats,
                &mut parse_elapsed,
            );
            match result {
                ParsedEntry::Stable { stamp, value } => {
                    store.shards[shard].insert(key.clone(), CacheEntry { stamp, value });
                    store.dirty_shards[shard] = true;
                    slots.push((order, false, ValueSlot::Cached { shard, key }));
                }
                ParsedEntry::Volatile(value) => {
                    stats.files_volatile += 1;
                    slots.push((order, true, ValueSlot::Volatile(volatile_values.len())));
                    volatile_values.push(Some((key, value)));
                }
                ParsedEntry::RetainedPrevious => {
                    stats.files_volatile += 1;
                    slots.push((order, true, ValueSlot::Cached { shard, key }));
                }
                ParsedEntry::Vanished | ParsedEntry::Skipped => {
                    if matches!(result, ParsedEntry::Vanished) {
                        active_keys.remove(&key);
                    }
                    store.dirty_shards[shard] |= store.shards[shard].remove(&key).is_some();
                }
            }
        }
        let before = store.shards[shard].len();
        store.shards[shard].retain(|key, _| active_keys.contains(key));
        let removed = before - store.shards[shard].len();
        stats.files_removed += removed;
        if removed > 0 || store.dirty_shards[shard] {
            any_dirty = true;
            store.dirty_shards[shard] = true;
            let started = Instant::now();
            let saved = store.write_dirty_shards(parent_dir)?;
            save_elapsed += started.elapsed();
            stats.shards_written += saved.shards_written;
            stats.shards_removed += saved.shards_removed;
            stats.cache_bytes_written = stats
                .cache_bytes_written
                .saturating_add(saved.bytes_written);
        }
        let mut entries = std::mem::take(&mut store.shards[shard]);
        for (key, entry) in &entries {
            stamps.insert(key.clone(), entry.stamp.clone());
        }
        let started = Instant::now();
        for (order, volatile, slot) in slots {
            let order = u32::try_from(order).unwrap_or(u32::MAX);
            match slot {
                ValueSlot::Cached { key, .. } => {
                    if let Some(entry) = entries.remove(&key) {
                        visit(shard, order, &key, volatile, entry.value);
                    }
                }
                ValueSlot::Volatile(idx) => {
                    if let Some((key, value)) = volatile_values[idx].take() {
                        visit(shard, order, &key, volatile, value);
                    }
                }
            }
        }
        reduce_elapsed += started.elapsed();
    }
    // Keep the migration source until every shard has succeeded, including cache hits.
    let _ = fs::remove_file(parent_dir.join(LEGACY_CACHE_FILE_NAME));
    stats.parse_ms = u64::try_from(parse_elapsed.as_millis()).unwrap_or(u64::MAX);
    stats.cache_save_ms = u64::try_from(save_elapsed.as_millis()).unwrap_or(u64::MAX);
    stats.reduce_ms = u64::try_from(reduce_elapsed.as_millis()).unwrap_or(u64::MAX);
    stats.cache_written = stats.shards_written > 0 || stats.shards_removed > 0;
    let any_volatile = stats.files_volatile > 0;
    let changed =
        any_dirty || stats.files_parsed > 0 || any_volatile || prev_projection_includes_volatile;
    Ok(StreamingRefreshOutcome {
        stamp_index: StampIndex {
            generation: prev_generation.wrapping_add(u64::from(changed)),
            stamps,
            projection_includes_volatile: any_volatile,
        },
        any_volatile,
    })
}

struct ParseTarget<'a, S> {
    path: &'a Path,
    shard: usize,
    key: &'a str,
    stat_before: S,
    now_sec: i64,
}

enum ParsedEntry<S, V> {
    Stable { stamp: S, value: V },
    Volatile(V),
    RetainedPrevious,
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
    pub claude: Option<StampIndex<FileStamp>>,
    pub codex: Option<StampIndex<FileStamp>>,
    pub codex_incremental: Option<crate::usage_ccusage::CodexIncremental>,
    pub grok: Option<StampIndex<FileStamp>>,
    pub kimi: Option<StampIndex<FileStamp>>,
    pub copilot: Option<StampIndex<FileStamp>>,
    pub agy: Option<StampIndex<SqliteStamp>>,
    pub projections: HashMap<&'static str, CachedProjection>,
}

type HomeCacheMap = HashMap<PathBuf, Arc<Mutex<HomeCacheState>>>;

static IN_MEMORY_CACHES: OnceLock<Mutex<HomeCacheMap>> = OnceLock::new();

#[doc(hidden)]
#[must_use]
pub fn in_memory_stamp_count(home: &Path) -> usize {
    let Some(state) = IN_MEMORY_CACHES.get().and_then(|map| {
        map.lock()
            .unwrap_or_else(PoisonError::into_inner)
            .get(home)
            .cloned()
    }) else {
        return 0;
    };
    let state = state.lock().unwrap_or_else(PoisonError::into_inner);
    [
        &state.claude,
        &state.codex,
        &state.grok,
        &state.kimi,
        &state.copilot,
    ]
    .into_iter()
    .flatten()
    .map(|index| index.stamps.len())
    .sum::<usize>()
        + state.agy.as_ref().map_or(0, |index| index.stamps.len())
}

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
/// forcing the next collection to reload `ccusage-file-cache.v2/` from disk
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

struct CountingWriter<W> {
    inner: W,
    bytes_written: u64,
}

impl<W> CountingWriter<W> {
    fn new(inner: W) -> Self {
        Self {
            inner,
            bytes_written: 0,
        }
    }

    fn bytes_written(&self) -> u64 {
        self.bytes_written
    }
}

impl<W: Write> Write for CountingWriter<W> {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        let written = self.inner.write(buf)?;
        self.bytes_written = self
            .bytes_written
            .saturating_add(u64::try_from(written).unwrap_or(u64::MAX));
        Ok(written)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.inner.flush()
    }
}

fn parse_shard_index(file_name: &str) -> Option<usize> {
    let hex = file_name.strip_prefix("shard-")?.strip_suffix(".zst")?;
    if hex.len() != 2
        || !hex
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
    {
        return None;
    }
    let idx = usize::from_str_radix(hex, 16).ok()?;
    (idx < SHARD_COUNT).then_some(idx)
}

fn load_shard_file<S, V>(
    path: &Path,
    schema_version: u32,
    parser_version: u32,
) -> Result<BTreeMap<String, CacheEntry<S, V>>, ()>
where
    S: DeserializeOwned,
    V: DeserializeOwned,
{
    let file = fs::File::open(path).map_err(|_| ())?;
    let decoder = zstd::stream::read::Decoder::new(BufReader::new(file)).map_err(|_| ())?;
    let limited = BufReader::new(decoder.take(MAX_SHARD_DECOMPRESSED_BYTES));
    let envelope = serde_json::from_reader::<_, CacheEnvelope<S, V>>(limited).map_err(|_| ())?;
    if envelope.schema_version != schema_version || envelope.parser_version != parser_version {
        return Err(());
    }
    Ok(envelope.entries)
}

fn write_shard_streaming<S, V>(
    shard_dir: &Path,
    shard: u8,
    envelope: &CacheEnvelopeRef<'_, S, V>,
) -> io::Result<u64>
where
    S: Serialize,
    V: Serialize,
{
    let file_name = shard_file_name(shard);
    let target = shard_dir.join(&file_name);
    let nonce = TEMP_NONCE.fetch_add(1, Ordering::Relaxed);
    let temporary = shard_dir.join(format!(".{file_name}.{}.{nonce}.tmp", std::process::id()));

    let write_result = (|| -> io::Result<u64> {
        let file = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&temporary)?;
        let writer = CountingWriter::new(BufWriter::new(file));
        let mut encoder = zstd::stream::write::Encoder::new(writer, ZSTD_COMPRESSION_LEVEL)?;
        serde_json::to_writer(&mut encoder, envelope)
            .map_err(|error| io::Error::other(error.to_string()))?;
        let mut writer = encoder.finish()?;
        writer.flush()?;
        Ok(writer.bytes_written())
    })();

    let bytes_written = match write_result {
        Ok(bytes) => bytes,
        Err(error) => {
            let _ = fs::remove_file(&temporary);
            return Err(error);
        }
    };

    if let Err(error) = fs::rename(&temporary, &target) {
        let _ = fs::remove_file(&temporary);
        return Err(error);
    }
    Ok(bytes_written)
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
    fn shard_index_is_deterministic_and_bounded() {
        let a = shard_index("/fixture/claude/session-a.jsonl");
        let b = shard_index("/fixture/claude/session-a.jsonl");
        assert_eq!(a, b);
        assert!(usize::from(a) < SHARD_COUNT);

        let mut buckets = HashSet::new();
        for idx in 0..1024 {
            let key = format!("/fixture/claude/session-{idx:04}.jsonl");
            let shard = shard_index(&key);
            assert!(usize::from(shard) < SHARD_COUNT);
            buckets.insert(shard);
        }
        assert!(
            buckets.len() >= 100,
            "expected well-distributed buckets, got {}",
            buckets.len()
        );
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
    fn store_recovers_cleanly_from_corrupt_and_mismatched_shards_keeping_healthy_ones() {
        let dir = temp_dir("corrupt-shards");
        let shard_dir = dir.join(CACHE_DIR_NAME);

        // Seed one healthy cached file on a shard index != 0x03.
        let healthy_file = (0_usize..)
            .map(|idx| dir.join(format!("healthy-{idx}.jsonl")))
            .find(|path| shard_index(&path_cache_key(path)) != 0x03)
            .expect("path outside shard 0x03");
        let healthy_shard_idx = shard_index(&path_cache_key(&healthy_file));
        fs::write(&healthy_file, b"healthy-payload").unwrap();
        age_file(&healthy_file, 60);

        let mut seed = FileCacheStore::<FileStamp, String>::new(2, 1);
        let mut seed_stats = ProviderCollectStats::default();
        let _ = seed.refresh_in_place(
            std::slice::from_ref(&healthy_file),
            now_unix_sec(),
            false,
            |p| fs::read_to_string(p),
            &mut seed_stats,
        );
        let seed_save = seed.save_dirty_shards(&dir).expect("seed save");
        assert_eq!(seed_save.shards_written, 1);
        let healthy_shard_path = shard_dir.join(shard_file_name(healthy_shard_idx));
        assert!(healthy_shard_path.is_file());

        // Uppercase shard hex filenames must be rejected by parse_shard_index.
        assert_eq!(parse_shard_index("shard-0a.zst"), Some(0x0a));
        assert_eq!(parse_shard_index("shard-0A.zst"), None);

        let bad_shard = shard_dir.join(shard_file_name(0x03));
        fs::write(&bad_shard, b"not-zstd-bytes").unwrap();
        let (mut store, corrupt) =
            FileCacheStore::<FileStamp, String>::load_from_disk(&shard_dir, 2, 1);
        assert_eq!(store.len(), 1, "healthy shard entry must survive");
        assert!(corrupt);
        assert!(store.has_dirty_shards());
        assert_eq!(store.dirty_shard_count(), 1);
        assert!(store.dirty_shards[0x03]);
        assert!(!store.dirty_shards[usize::from(healthy_shard_idx)]);

        // Healthy entry serves a cache hit without re-parsing.
        let mut hit_stats = ProviderCollectStats::default();
        let plan = store.refresh_in_place(
            std::slice::from_ref(&healthy_file),
            now_unix_sec(),
            false,
            |_| -> io::Result<String> { panic!("healthy entry must hit cache") },
            &mut hit_stats,
        );
        match plan {
            RefreshPlan::Updated(refreshed) => {
                assert_eq!(
                    store.resolve_refs(&refreshed),
                    vec![&"healthy-payload".to_string()]
                );
            }
            RefreshPlan::Unchanged => panic!("expected updated while corrupt shard is dirty"),
        }
        assert_eq!(hit_stats.files_cache_hit, 1);
        assert_eq!(hit_stats.files_parsed, 0);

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
        fs::write(&bad_shard, encoded).unwrap();
        let (mut store, corrupt) =
            FileCacheStore::<FileStamp, String>::load_from_disk(&shard_dir, 2, 1);
        assert_eq!(
            store.len(),
            1,
            "healthy shard entry must survive version mismatch"
        );
        assert!(corrupt);
        assert_eq!(store.dirty_shard_count(), 1);
        assert!(store.dirty_shards[0x03]);
        assert!(!store.dirty_shards[usize::from(healthy_shard_idx)]);

        // Saving removes only the empty corrupt shard file, keeping the healthy shard intact.
        let save = store.save_dirty_shards(&dir).expect("save dirty");
        assert_eq!(save.shards_written, 0);
        assert_eq!(save.shards_removed, 1);
        assert!(!bad_shard.exists());
        assert!(healthy_shard_path.is_file());

        fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn recent_file_is_volatile_and_aged_file_becomes_stable_then_gc_removes_shard() {
        let dir = temp_dir("lifecycle");
        let file = dir.join("one.jsonl");
        fs::write(&file, b"payload-1").unwrap();

        let mut store = FileCacheStore::<FileStamp, String>::new(2, 1);
        let mut stats = ProviderCollectStats::default();
        let now = now_unix_sec();
        let plan = store.refresh_in_place(
            std::slice::from_ref(&file),
            now,
            false,
            |p| fs::read_to_string(p),
            &mut stats,
        );
        match plan {
            RefreshPlan::Updated(refreshed) => {
                let refs = store.resolve_refs(&refreshed);
                assert_eq!(refs, vec![&"payload-1".to_string()]);
                assert!(!store.has_dirty_shards());
            }
            RefreshPlan::Unchanged => panic!("expected updated"),
        }
        assert_eq!(stats.files_parsed, 1);
        assert_eq!(stats.files_volatile, 1);
        assert!(store.is_empty());

        age_file(&file, 60);
        let mut stats2 = ProviderCollectStats::default();
        let plan2 = store.refresh_in_place(
            std::slice::from_ref(&file),
            now,
            false,
            |p| fs::read_to_string(p),
            &mut stats2,
        );
        match plan2 {
            RefreshPlan::Updated(refreshed) => {
                let refs = store.resolve_refs(&refreshed);
                assert_eq!(refs, vec![&"payload-1".to_string()]);
                assert_eq!(store.dirty_shard_count(), 1);
            }
            RefreshPlan::Unchanged => panic!("expected updated"),
        }
        let saved = store.save_dirty_shards(&dir).expect("save");
        assert_eq!(saved.shards_written, 1);
        assert!(saved.bytes_written > 0);
        assert!(!store.has_dirty_shards());

        let shard_path = dir
            .join(CACHE_DIR_NAME)
            .join(shard_file_name(shard_index(&path_cache_key(&file))));
        assert!(shard_path.is_file());

        // Cached file becomes volatile: returns fresh value, keeps prior entry, writes 0 shards.
        fs::write(&file, b"payload-volatile-2").unwrap();
        let mut stats_vol = ProviderCollectStats::default();
        let plan_vol = store.refresh_in_place(
            std::slice::from_ref(&file),
            now_unix_sec(),
            true,
            |p| fs::read_to_string(p),
            &mut stats_vol,
        );
        match plan_vol {
            RefreshPlan::Updated(refreshed) => {
                let refs = store.resolve_refs(&refreshed);
                assert_eq!(refs, vec![&"payload-volatile-2".to_string()]);
                assert!(!store.has_dirty_shards(), "volatile must not dirty shard");
            }
            RefreshPlan::Unchanged => panic!("expected updated on volatile"),
        }
        assert_eq!(stats_vol.files_volatile, 1);
        assert_eq!(store.len(), 1);

        // Once settled, writes exactly 1 shard.
        age_file(&file, 60);
        let mut stats_settle = ProviderCollectStats::default();
        let plan_settle = store.refresh_in_place(
            std::slice::from_ref(&file),
            now_unix_sec(),
            true,
            |p| fs::read_to_string(p),
            &mut stats_settle,
        );
        match plan_settle {
            RefreshPlan::Updated(refreshed) => {
                let refs = store.resolve_refs(&refreshed);
                assert_eq!(refs, vec![&"payload-volatile-2".to_string()]);
                assert_eq!(store.dirty_shard_count(), 1);
            }
            RefreshPlan::Unchanged => panic!("expected updated on settle"),
        }
        let saved2 = store.save_dirty_shards(&dir).expect("save settled");
        assert_eq!(saved2.shards_written, 1);

        // Warm hit short-circuits cleanly.
        let mut stats3 = ProviderCollectStats::default();
        let plan3 = store.refresh_in_place(
            std::slice::from_ref(&file),
            now_unix_sec(),
            true,
            |_| -> io::Result<String> { panic!("must not parse on cache hit") },
            &mut stats3,
        );
        assert!(matches!(plan3, RefreshPlan::Unchanged));
        assert_eq!(stats3.files_cache_hit, 1);
        assert_eq!(stats3.files_parsed, 0);

        // GC removes the sole entry and deletes the shard file on disk.
        fs::remove_file(&file).unwrap();
        let mut stats4 = ProviderCollectStats::default();
        let plan4 = store.refresh_in_place(
            &[],
            now_unix_sec(),
            true,
            |p| fs::read_to_string(p),
            &mut stats4,
        );
        match plan4 {
            RefreshPlan::Updated(refreshed) => {
                assert!(store.resolve_refs(&refreshed).is_empty());
                assert_eq!(store.dirty_shard_count(), 1);
            }
            RefreshPlan::Unchanged => panic!("expected updated on GC"),
        }
        assert_eq!(stats4.files_removed, 1);
        assert!(store.is_empty());
        let saved3 = store.save_dirty_shards(&dir).expect("save gc");
        assert_eq!(saved3.shards_written, 0);
        assert_eq!(saved3.shards_removed, 1);
        assert!(!shard_path.exists());

        fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn exiting_volatile_without_dirty_shards_advances_generation() {
        let dir = temp_dir("volatile-exit-gen");
        let stable_f = dir.join("stable-f.jsonl");
        let volatile_g = dir.join("volatile-g.jsonl");
        fs::write(&stable_f, b"stable-F").unwrap();
        age_file(&stable_f, 60);

        let mut store = FileCacheStore::<FileStamp, String>::new(2, 1);
        let mut stats1 = ProviderCollectStats::default();
        let plan1 = store.refresh_in_place(
            std::slice::from_ref(&stable_f),
            now_unix_sec(),
            false,
            |p| fs::read_to_string(p),
            &mut stats1,
        );
        assert!(matches!(plan1, RefreshPlan::Updated(_)));
        let _ = store.save_dirty_shards(&dir).expect("save F");
        let gen_stable = store.generation();
        assert!(!store.has_dirty_shards());

        // New volatile file G appears: generation advances and projection includes G.
        fs::write(&volatile_g, b"volatile-G").unwrap();
        let mut stats2 = ProviderCollectStats::default();
        let plan2 = store.refresh_in_place(
            &[stable_f.clone(), volatile_g.clone()],
            now_unix_sec(),
            true,
            |p| fs::read_to_string(p),
            &mut stats2,
        );
        match plan2 {
            RefreshPlan::Updated(refreshed) => {
                assert_eq!(
                    store.resolve_refs(&refreshed),
                    vec![&"stable-F".to_string(), &"volatile-G".to_string()]
                );
            }
            RefreshPlan::Unchanged => panic!("expected updated when volatile G appears"),
        }
        assert_eq!(stats2.files_volatile, 1);
        assert!(!store.has_dirty_shards());
        let gen_with_g = store.generation();
        assert_ne!(gen_with_g, gen_stable);

        // Volatile file G vanishes before settling: 0 parses, 0 volatile, 0 dirty shards,
        // yet store.generation() MUST advance so a stale projection tagged with `gen_with_g`
        // can never short-circuit even if persisting the new projection transiently fails.
        fs::remove_file(&volatile_g).unwrap();
        let mut stats3 = ProviderCollectStats::default();
        let plan3 = store.refresh_in_place(
            std::slice::from_ref(&stable_f),
            now_unix_sec(),
            true,
            |_| -> io::Result<String> { panic!("F must remain a cache hit") },
            &mut stats3,
        );
        match plan3 {
            RefreshPlan::Updated(refreshed) => {
                assert_eq!(
                    store.resolve_refs(&refreshed),
                    vec![&"stable-F".to_string()]
                );
            }
            RefreshPlan::Unchanged => {
                panic!("must not short-circuit on the cycle exiting volatile state")
            }
        }
        assert_eq!(stats3.files_cache_hit, 1);
        assert_eq!(stats3.files_parsed, 0);
        assert_eq!(stats3.files_volatile, 0);
        assert!(!store.has_dirty_shards());
        let gen_after_exit = store.generation();
        assert_ne!(
            gen_after_exit, gen_with_g,
            "generation must advance when exiting volatile state so stale projections cannot short-circuit"
        );

        // Once the caller records a projection at `gen_after_exit`, the next idle cycle short-circuits.
        let mut stats4 = ProviderCollectStats::default();
        let plan4 = store.refresh_in_place(
            std::slice::from_ref(&stable_f),
            now_unix_sec(),
            true,
            |_| -> io::Result<String> { panic!("must short-circuit once clean") },
            &mut stats4,
        );
        assert!(matches!(plan4, RefreshPlan::Unchanged));
        assert_eq!(stats4.files_cache_hit, 1);
        assert_eq!(stats4.files_parsed, 0);

        fs::remove_dir_all(dir).ok();
    }
}
