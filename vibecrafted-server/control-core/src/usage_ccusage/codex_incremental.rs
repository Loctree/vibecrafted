//! RAM-only dependency index and selective Codex shard reduction.

use super::*;
use crate::usage_ccusage_cache::{SHARD_COUNT, refresh_shards_streaming_selected, shard_index};
use sha2::{Digest, Sha256};

// Only dependency keys and completed rows survive between collections; event
// payloads and reducer groups are deliberately never retained here.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
enum CodexDependency {
    Session(String),
    SessionHash(u64, usize),
    Response(String),
}

#[derive(Clone, Debug)]
pub(super) struct CodexFileMeta {
    order: usize,
    meta_session_id: Option<String>,
    raw_session_id: String,
    parent_id: Option<String>,
    meta_timestamp: Option<TimestampMs>,
    pub(super) parent_digest: [u8; 32],
    volatile: bool,
    dependencies: Vec<CodexDependency>,
    sessions: BTreeSet<String>,
}

impl CodexFileMeta {
    pub(super) fn new(order: usize, volatile: bool, file: &CodexCachedFile) -> Self {
        let mut dependencies = std::collections::HashSet::new();
        let mut sessions = BTreeSet::new();
        let mut raw_sessions = std::collections::HashSet::new();
        for event in &file.events {
            raw_sessions.insert(event.session_id.as_str());
            if let Some(id) = &event.response_id {
                dependencies.insert(CodexDependency::Response(id.clone()));
            }
        }
        for raw in raw_sessions {
            let session = session_key("codex", raw);
            sessions.insert(session.clone());
            dependencies.insert(CodexDependency::Session(session));
            dependencies.insert(CodexDependency::SessionHash(
                ccusage_adapter_codex::session_dedupe_hash(raw),
                raw.len(),
            ));
        }
        Self {
            order,
            meta_session_id: file.meta_session_id.clone(),
            raw_session_id: file.session_id.clone(),
            parent_id: file.parent_id.clone(),
            meta_timestamp: file.meta_timestamp,
            parent_digest: codex_parent_digest(file),
            volatile,
            dependencies: dependencies.into_iter().collect(),
            sessions,
        }
    }
}

pub(crate) struct CodexIncremental {
    pub(super) generation: u64,
    pub(super) speed: ccusage_adapter_codex::CodexSpeedPolicy,
    pub(super) order: Vec<String>,
    files: HashMap<String, CodexFileMeta>,
    rows: BTreeMap<String, ProjectedSession>,
}

// Parsed events always inherit their file's session ID. Source grouping can
// change that ID without changing the file bytes or its filesystem stamp.
pub(super) fn codex_set_session_id(file: &mut CodexCachedFile, expected: &str) {
    if file.session_id != expected {
        file.session_id = expected.to_owned();
    }
    for event in &mut file.events {
        if event.session_id != expected {
            event.session_id = expected.to_owned();
        }
    }
}

pub(super) fn codex_raw_ids_match(
    cached: &CodexIncremental,
    expected: &HashMap<String, String>,
) -> bool {
    cached.files.len() == expected.len()
        && cached
            .files
            .iter()
            .all(|(key, meta)| expected.get(key) == Some(&meta.raw_session_id))
}

pub(super) fn codex_incremental_snapshot(
    index: &StampIndex<FileStamp>,
    discovered: &[PathBuf],
    files: HashMap<String, CodexFileMeta>,
    sessions: &[ProjectedSession],
    speed: ccusage_adapter_codex::CodexSpeedPolicy,
) -> Option<CodexIncremental> {
    let order: Vec<_> = discovered.iter().map(|path| path_cache_key(path)).collect();
    if files.len() != order.len()
        || order.iter().any(|key| {
            files
                .get(key)
                .is_none_or(|meta| !meta.volatile && !index.stamps.contains_key(key))
        })
    {
        return None;
    }
    let ids: BTreeSet<&str> = files
        .values()
        .flat_map(|file| file.sessions.iter().map(String::as_str))
        .collect();
    if sessions.iter().any(|row| !ids.contains(row.id.as_str())) {
        return None;
    }
    Some(CodexIncremental {
        generation: index.generation,
        speed,
        order,
        files,
        rows: sessions
            .iter()
            .map(|row| (row.id.clone(), row.clone()))
            .collect(),
    })
}

// Shared session and response keys connect files in both generations. Parent
// replay is directional: only a changed raw parent can invalidate its children.
fn codex_affected(
    old: &HashMap<String, CodexFileMeta>,
    new: &HashMap<String, CodexFileMeta>,
    changed: &std::collections::HashSet<String>,
    unchanged_parent: Option<(&str, &str)>,
) -> std::collections::HashSet<String> {
    fn root(parents: &mut [usize], mut index: usize) -> usize {
        while parents[index] != index {
            parents[index] = parents[parents[index]];
            index = parents[index];
        }
        index
    }
    let mut files = HashMap::<&str, usize>::new();
    for key in old.keys().chain(new.keys()) {
        let next = files.len();
        files.entry(key).or_insert(next);
    }
    let mut parents: Vec<_> = (0..files.len()).collect();
    let mut owner = HashMap::<&CodexDependency, usize>::new();
    for (key, meta) in old.iter().chain(new.iter()) {
        let index = files[key.as_str()];
        for dependency in &meta.dependencies {
            if let Some(other) = owner.get(dependency) {
                let a = root(&mut parents, index);
                let b = root(&mut parents, *other);
                parents[a] = b;
            } else {
                owner.insert(dependency, index);
            }
        }
    }
    let mut children = HashMap::<&str, Vec<&str>>::new();
    for (key, meta) in old.iter().chain(new.iter()) {
        if let Some(parent) = meta.parent_id.as_deref() {
            children.entry(parent).or_default().push(key);
        }
    }
    let mut seeds = changed.clone();
    for key in changed {
        for meta in [old.get(key), new.get(key)].into_iter().flatten() {
            if let Some(id) = meta.meta_session_id.as_deref()
                && !unchanged_parent.is_some_and(|(path, parent)| path == key && parent == id)
                && let Some(dependents) = children.get(id)
            {
                seeds.extend(dependents.iter().map(|child| (*child).to_owned()));
            }
        }
    }
    let roots: std::collections::HashSet<_> = seeds
        .iter()
        .filter_map(|key| files.get(key.as_str()))
        .map(|index| root(&mut parents, *index))
        .collect();
    files
        .into_iter()
        .filter(|(_, index)| roots.contains(&root(&mut parents, *index)))
        .map(|(key, _)| key.to_owned())
        .collect()
}

// Only ordinary usage can keep the first spelling of a timestamp. Files
// sharing a session hash may contain that same deduplication key.
fn codex_order_sensitive_files(
    metadata: &HashMap<String, CodexFileMeta>,
    scope: Option<&std::collections::HashSet<String>>,
) -> std::collections::HashSet<String> {
    let mut owners = HashMap::<&CodexDependency, &str>::new();
    let mut collisions = std::collections::HashSet::new();
    for (key, meta) in metadata {
        if scope.is_some_and(|scope| !scope.contains(key)) {
            continue;
        }
        for dependency in &meta.dependencies {
            if !matches!(dependency, CodexDependency::SessionHash(..)) {
                continue;
            }
            if let Some(owner) = owners.get(dependency) {
                if *owner != key {
                    collisions.insert((*owner).to_owned());
                    collisions.insert(key.clone());
                }
            } else {
                owners.insert(dependency, key);
            }
        }
    }
    collisions
}

pub(super) type CodexReduction = (
    StampIndex<FileStamp>,
    Vec<ProjectedSession>,
    HashMap<String, CodexFileMeta>,
);

pub(super) fn codex_relative_order_unchanged(old: &[String], new: &[String]) -> bool {
    let old_set: std::collections::HashSet<_> = old.iter().collect();
    let new_set: std::collections::HashSet<_> = new.iter().collect();
    old_set.len() == old.len()
        && new_set.len() == new.len()
        && old
            .iter()
            .filter(|key| new_set.contains(key))
            .eq(new.iter().filter(|key| old_set.contains(key)))
}

pub(super) fn add_codex_attempt(stats: &mut ProviderCollectStats, previous: &ProviderCollectStats) {
    stats.files_parsed = stats.files_parsed.saturating_add(previous.files_parsed);
    stats.files_removed = stats.files_removed.saturating_add(previous.files_removed);
    stats.logical_bytes_read = stats
        .logical_bytes_read
        .saturating_add(previous.logical_bytes_read);
    stats.shards_written = stats.shards_written.saturating_add(previous.shards_written);
    stats.shards_removed = stats.shards_removed.saturating_add(previous.shards_removed);
    stats.cache_bytes_written = stats
        .cache_bytes_written
        .saturating_add(previous.cache_bytes_written);
    stats.cache_written |= previous.cache_written;
    stats.parse_ms = stats.parse_ms.saturating_add(previous.parse_ms);
    stats.cache_save_ms = stats.cache_save_ms.saturating_add(previous.cache_save_ms);
    stats.reduce_ms = stats.reduce_ms.saturating_add(previous.reduce_ms);
}

// Fingerprint the exact parent stream used by replay, so a valid-looking but
// replaced cache entry cannot authorize reuse of children from an older pass.
pub(super) fn codex_parent_digest(file: &CodexCachedFile) -> [u8; 32] {
    fn text(hash: &mut Sha256, value: &str) {
        hash.update((value.len() as u64).to_le_bytes());
        hash.update(value.as_bytes());
    }
    let mut hash = Sha256::new();
    for event in file
        .events
        .iter()
        .filter(|event| event.response_id.is_none())
    {
        hash.update([0]);
        text(&mut hash, &event.timestamp);
        for value in [
            event.input_tokens,
            event.cached_input_tokens,
            event.cache_creation_tokens,
            event.output_tokens,
            event.reasoning_output_tokens,
            event.total_tokens,
        ] {
            hash.update(value.to_le_bytes());
        }
    }
    hash.update([1]);
    for (id, timestamp) in &file.compaction_history {
        text(&mut hash, id);
        match timestamp {
            Some(timestamp) => {
                hash.update([1]);
                hash.update(timestamp.as_millis().to_le_bytes());
            }
            None => hash.update([0]),
        }
    }
    hash.finalize().into()
}

// Parent replay consumes only response-less usage up to each fork and the
// compaction history. Compare the old cached payload while it is already in
// scope, never retaining events across collections.
fn codex_parent_append_preserves_forks(
    old: &CodexCachedFile,
    new: &CodexCachedFile,
    forks: &[Option<TimestampMs>],
) -> bool {
    if old.path != new.path
        || old.session_id != new.session_id
        || old.meta_session_id != new.meta_session_id
        || old.parent_id != new.parent_id
        || old.meta_timestamp != new.meta_timestamp
        || old.rewritten_burst_start != new.rewritten_burst_start
        || old.compaction_history != new.compaction_history
        || new.events.len() <= old.events.len()
        || !new.events.starts_with(&old.events)
    {
        return false;
    }
    new.events[old.events.len()..]
        .iter()
        .filter(|event| event.response_id.is_none())
        .all(|event| {
            let Some(timestamp) = ccusage_core::parse_ts_timestamp(&event.timestamp) else {
                return false;
            };
            forks
                .iter()
                .all(|fork| fork.is_some_and(|at| timestamp > at))
        })
}

pub(super) fn reduce_codex_incremental(
    dir: &Path,
    parser_version: u32,
    discovered: &[PathBuf],
    stats: &mut ProviderCollectStats,
    context: (
        &SharedArgs,
        &PricingMap,
        ccusage_adapter_codex::CodexSpeedPolicy,
        &HashMap<String, String>,
    ),
    previous: &StampIndex<FileStamp>,
    cached: CodexIncremental,
) -> Result<CodexReduction, ()> {
    let (shared, pricing, speed, raw_ids) = context;
    let mut selected = [false; SHARD_COUNT];
    let mut changed = std::collections::HashSet::new();
    for path in discovered {
        let key = path_cache_key(path);
        let stamp = FileStamp::capture(path).map_err(|_| ())?;
        if previous.stamps.get(&key) != Some(&stamp)
            || cached.files.get(&key).is_some_and(|meta| {
                meta.volatile || raw_ids.get(&key) != Some(&meta.raw_session_id)
            })
        {
            selected[usize::from(shard_index(&key))] = true;
            changed.insert(key);
        }
    }
    let current: std::collections::HashSet<_> =
        discovered.iter().map(|path| path_cache_key(path)).collect();
    for key in &cached.order {
        if !current.contains(key) {
            selected[usize::from(shard_index(key))] = true;
            changed.insert(key.clone());
        }
    }
    if changed.is_empty() {
        return Err(());
    }
    let single_shard = selected.iter().filter(|selected| **selected).count() == 1;
    let candidate = if changed.len() == 1
        && cached.order
            == discovered
                .iter()
                .map(|path| path_cache_key(path))
                .collect::<Vec<_>>()
        && !previous.projection_includes_volatile
    {
        let key = changed.iter().next().expect("one changed file");
        cached.files.get(key).and_then(|meta| {
            let id = meta.meta_session_id.as_ref()?;
            if raw_ids.get(key) != Some(&meta.raw_session_id)
                || meta.parent_id.as_ref() == Some(id)
                || cached
                    .files
                    .values()
                    .filter(|file| file.meta_session_id.as_ref() == Some(id))
                    .count()
                    != 1
            {
                return None;
            }
            let forks: Vec<_> = cached
                .files
                .values()
                .filter(|file| file.parent_id.as_ref() == Some(id))
                .map(|file| file.meta_timestamp)
                .collect();
            (!forks.is_empty()).then(|| (key.clone(), id.clone(), forks, meta.parent_digest))
        })
    } else {
        None
    };
    let mut parent_unchanged = false;
    let CodexIncremental {
        mut files,
        rows: cached_rows,
        ..
    } = cached;
    let selected_keys: Vec<_> = files
        .keys()
        .filter(|key| selected[usize::from(shard_index(key))])
        .cloned()
        .collect();
    let mut old_selected = HashMap::new();
    for key in selected_keys {
        if let Some(meta) = files.remove(&key) {
            old_selected.insert(key, meta);
        }
    }
    let mut metadata = files;
    for (order, path) in discovered.iter().enumerate() {
        if let Some(meta) = metadata.get_mut(&path_cache_key(path)) {
            meta.order = order;
        }
    }
    let mut overlay = HashMap::new();
    let config = StreamingRefreshConfig {
        parent_dir: dir,
        schema_version: CACHE_SCHEMA_VERSION,
        parser_version,
        prev_generation: previous.generation,
        prev_projection_includes_volatile: previous.projection_includes_volatile,
    };
    let mut outcome = refresh_shards_streaming_selected::<FileStamp, CodexCachedFile, _, _, _>(
        config,
        discovered,
        stats,
        |path, previous_entry, _| {
            let parsed = if let Some(id) = raw_ids.get(&path_cache_key(path)) {
                ccusage_adapter_codex::parse_codex_file_with_session_id(path, id)
            } else {
                ccusage_adapter_codex::parse_codex_file(path)
            };
            if let Some((key, _, forks, digest)) = &candidate
                && path_cache_key(path) == *key
            {
                parent_unchanged = previous_entry.is_some_and(|(stamp, old)| {
                    previous.stamps.get(key) == Some(stamp)
                        && codex_parent_digest(old) == *digest
                        && parsed
                            .as_ref()
                            .is_ok_and(|new| codex_parent_append_preserves_forks(old, new, forks))
                });
            }
            parsed
        },
        |_, order, key, volatile, mut file| {
            if let Some(expected) = raw_ids.get(key) {
                codex_set_session_id(&mut file, expected);
            }
            metadata.insert(
                key.to_owned(),
                CodexFileMeta::new(order as usize, volatile, &file),
            );
            if single_shard || volatile {
                overlay.insert(key.to_owned(), file);
            }
        },
        Some((&selected, previous)),
    )
    .map_err(|_| ())?;
    if metadata.len() != discovered.len()
        || discovered.iter().any(|path| {
            let key = path_cache_key(path);
            metadata
                .get(&key)
                .is_none_or(|meta| !meta.volatile && !outcome.stamp_index.stamps.contains_key(&key))
        })
    {
        return Err(());
    }
    for (key, stamp) in &outcome.stamp_index.stamps {
        if previous.stamps.get(key) != Some(stamp) {
            changed.insert(key.clone());
        }
    }
    for (key, meta) in &metadata {
        if meta.volatile {
            changed.insert(key.clone());
        }
    }
    let unchanged_parent = candidate.as_ref().and_then(|(key, id, _, _)| {
        (parent_unchanged && changed.len() == 1 && changed.contains(key))
            .then_some((key.as_str(), id.as_str()))
    });
    if outcome.stamp_index.generation == previous.generation {
        outcome.stamp_index.generation = previous.generation.wrapping_add(1);
    }
    let affected = codex_affected(&old_selected, &metadata, &changed, unchanged_parent);
    let started = Instant::now();
    let projected = project_codex_affected(
        dir,
        parser_version,
        &outcome.stamp_index.stamps,
        &metadata,
        &affected,
        &overlay,
        (shared, pricing, speed),
    )?;
    let mut rows = cached_rows;
    for key in &affected {
        for meta in [old_selected.get(key), metadata.get(key)]
            .into_iter()
            .flatten()
        {
            for id in &meta.sessions {
                rows.remove(id);
            }
        }
    }
    for row in projected {
        rows.insert(row.id.clone(), row);
    }
    stats.reduce_ms = stats.reduce_ms.saturating_add(elapsed_ms(started));
    Ok((outcome.stamp_index, rows.into_values().collect(), metadata))
}

fn codex_load_entries(
    dir: &Path,
    shard: usize,
    parser_version: u32,
    metadata: &HashMap<String, CodexFileMeta>,
) -> HashMap<String, CacheEntry<FileStamp, CodexCachedFile>> {
    let mut entries = load_shard_entries::<FileStamp, CodexCachedFile>(
        dir,
        shard,
        CACHE_SCHEMA_VERSION,
        parser_version,
    );
    for (key, entry) in &mut entries {
        if let Some(meta) = metadata.get(key) {
            codex_set_session_id(&mut entry.value, &meta.raw_session_id);
        }
    }
    entries
}

// Load only the affected component, in the same root/child order as the full
// reducer. Reusing the refreshed shard avoids opening it a second time.
fn project_codex_affected(
    dir: &Path,
    parser_version: u32,
    stamps: &HashMap<String, FileStamp>,
    metadata: &HashMap<String, CodexFileMeta>,
    affected: &std::collections::HashSet<String>,
    overlay: &HashMap<String, CodexCachedFile>,
    context: (
        &SharedArgs,
        &PricingMap,
        ccusage_adapter_codex::CodexSpeedPolicy,
    ),
) -> Result<Vec<ProjectedSession>, ()> {
    let (shared, pricing, speed) = context;
    let ordered = !codex_order_sensitive_files(metadata, Some(affected)).is_empty();
    let mut by_shard = BTreeMap::<usize, Vec<&str>>::new();
    let mut parents_by_id = HashMap::<&str, Vec<(usize, &str)>>::new();
    for (key, meta) in metadata {
        if let Some(id) = meta.meta_session_id.as_deref() {
            parents_by_id.entry(id).or_default().push((meta.order, key));
        }
    }
    for candidates in parents_by_id.values_mut() {
        candidates.sort_unstable_by_key(|candidate| candidate.0);
    }
    let mut parent_orders = std::collections::HashSet::new();
    let mut parent_for_child = HashMap::new();
    let mut needed = std::collections::HashSet::<&str>::new();
    for key in affected {
        let Some(meta) = metadata.get(key) else {
            continue;
        };
        needed.insert(key);
        if let Some((order, parent_key)) = meta.parent_id.as_deref().and_then(|id| {
            parents_by_id
                .get(id)?
                .iter()
                .copied()
                .find(|(order, _)| *order != meta.order)
        }) {
            parent_orders.insert(order);
            parent_for_child.insert(meta.order, order);
            needed.insert(parent_key);
        }
    }
    for key in needed {
        by_shard
            .entry(usize::from(shard_index(key)))
            .or_default()
            .push(key);
    }
    for keys in by_shard.values_mut() {
        keys.sort_unstable_by_key(|key| metadata[*key].order);
    }
    let mut reducer = CodexStreamReducer::new(shared, AgentReportKind::Session);
    let shard_dir = dir.join(CACHE_DIR_NAME);
    // Registering parents is independent of root reduction, so these share a
    // pass; children still run after every parent has been registered. A single
    // refreshed shard or volatile files can remain in the overlay while
    // another shard is read.
    for phase in 0..2 {
        for (shard, keys) in &by_shard {
            let needed = |key: &str, meta: &CodexFileMeta| match phase {
                0 => {
                    (!ordered && affected.contains(key) && meta.parent_id.is_none())
                        || parent_orders.contains(&meta.order)
                }
                _ => !ordered && affected.contains(key) && meta.parent_id.is_some(),
            };
            if !keys.iter().any(|key| needed(key, &metadata[*key])) {
                continue;
            }
            let entries = if keys
                .iter()
                .any(|key| needed(key, &metadata[*key]) && !overlay.contains_key(*key))
            {
                codex_load_entries(&shard_dir, *shard, parser_version, metadata)
            } else {
                HashMap::new()
            };
            for key in keys {
                let meta = &metadata[*key];
                if !needed(key, meta) {
                    continue;
                }
                let file = if let Some(file) = overlay.get(*key) {
                    file
                } else {
                    let entry = entries.get(*key).ok_or(())?;
                    if stamps.get(*key) != Some(&entry.stamp) {
                        return Err(());
                    }
                    &entry.value
                };
                match phase {
                    0 => {
                        if !ordered && affected.contains(*key) && meta.parent_id.is_none() {
                            reducer.push_root_file(meta.order, file).map_err(|_| ())?;
                        }
                        if parent_orders.contains(&meta.order) {
                            if codex_parent_digest(file) != meta.parent_digest {
                                return Err(());
                            }
                            reducer.register_parent_file(meta.order, file);
                        }
                    }
                    _ => {
                        let parent = parent_for_child.get(&meta.order).copied();
                        reducer
                            .push_child_file(meta.order, parent, file)
                            .map_err(|_| ())?;
                    }
                }
            }
        }
    }
    if ordered {
        let mut keys: Vec<_> = affected
            .iter()
            .filter(|key| metadata.contains_key(*key))
            .collect();
        keys.sort_unstable_by_key(|key| metadata[*key].order);
        let mut loaded = None;
        let mut entries = HashMap::new();
        for key in keys {
            let meta = &metadata[key];
            let file = if let Some(file) = overlay.get(key) {
                file
            } else {
                let shard = usize::from(shard_index(key));
                if loaded != Some(shard) {
                    entries = codex_load_entries(&shard_dir, shard, parser_version, metadata);
                    loaded = Some(shard);
                }
                let entry = entries.get(key).ok_or(())?;
                if stamps.get(key) != Some(&entry.stamp) {
                    return Err(());
                }
                &entry.value
            };
            let parent = parent_for_child.get(&meta.order).copied();
            reducer
                .push_child_file(meta.order, parent, file)
                .map_err(|_| ())?;
        }
    }
    Ok(project_codex_groups_with_speed(
        reducer.finish(),
        pricing,
        speed,
    ))
}

// The full streaming pass is shard-ordered. Re-reduce only components whose
// ordinary deduplication could depend on discovery order.
pub(super) fn codex_correct_full_order(
    dir: &Path,
    parser_version: u32,
    stamps: &HashMap<String, FileStamp>,
    metadata: &HashMap<String, CodexFileMeta>,
    overlay: &HashMap<String, CodexCachedFile>,
    sessions: &mut Vec<ProjectedSession>,
    context: (
        &SharedArgs,
        &PricingMap,
        ccusage_adapter_codex::CodexSpeedPolicy,
    ),
) -> Result<(), ()> {
    let changed = codex_order_sensitive_files(metadata, None);
    if changed.is_empty() {
        return Ok(());
    }
    let affected = codex_affected(&HashMap::new(), metadata, &changed, None);
    let corrected = project_codex_affected(
        dir,
        parser_version,
        stamps,
        metadata,
        &affected,
        overlay,
        context,
    )?;
    let mut rows: BTreeMap<_, _> = std::mem::take(sessions)
        .into_iter()
        .map(|row| (row.id.clone(), row))
        .collect();
    for key in &affected {
        if let Some(meta) = metadata.get(key) {
            for id in &meta.sessions {
                rows.remove(id);
            }
        }
    }
    for row in corrected {
        rows.insert(row.id.clone(), row);
    }
    *sessions = rows.into_values().collect();
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn codex_order_allows_insertions_and_removals_but_not_reordering() {
        let old = ["a", "b", "c"].map(str::to_owned);
        assert!(codex_relative_order_unchanged(
            &old,
            &["new".into(), "a".into(), "c".into()]
        ));
        assert!(!codex_relative_order_unchanged(
            &old,
            &["c".into(), "a".into()]
        ));
        assert!(!codex_relative_order_unchanged(
            &old,
            &["a".into(), "a".into()]
        ));
    }

    #[test]
    fn parent_append_requires_unchanged_replay_and_late_events() {
        fn event(timestamp: &str) -> ccusage_adapter_codex::CodexTokenUsageEvent {
            ccusage_adapter_codex::CodexTokenUsageEvent {
                session_id: "parent".into(),
                response_id: None,
                timestamp: timestamp.into(),
                model: Some("model".into()),
                input_tokens: 1,
                cached_input_tokens: 0,
                cache_creation_tokens: 0,
                output_tokens: 1,
                reasoning_output_tokens: 0,
                total_tokens: 2,
                is_fallback_model: false,
                service_tier: None,
            }
        }
        let old = CodexCachedFile {
            path: PathBuf::from("parent.jsonl"),
            session_id: "parent".into(),
            meta_session_id: Some("parent".into()),
            parent_id: None,
            meta_timestamp: None,
            rewritten_burst_start: None,
            events: vec![event("2026-01-01T00:00:00Z")],
            compaction_history: BTreeMap::new(),
        };
        let fork = ccusage_core::parse_ts_timestamp("2026-01-01T00:00:10Z");
        let mut new = old.clone();
        new.events.push(event("2026-01-01T00:00:20Z"));
        assert!(codex_parent_append_preserves_forks(&old, &new, &[fork]));
        assert!(!codex_parent_append_preserves_forks(&old, &new, &[None]));
        new.events[1].timestamp = "2026-01-01T00:00:10Z".into();
        assert!(!codex_parent_append_preserves_forks(&old, &new, &[fork]));
        new.events[1].timestamp = "invalid".into();
        assert!(!codex_parent_append_preserves_forks(&old, &new, &[fork]));
        new.events[1].timestamp = "2026-01-01T00:00:20Z".into();
        new.events[0].input_tokens += 1;
        assert!(!codex_parent_append_preserves_forks(&old, &new, &[fork]));
        assert_ne!(codex_parent_digest(&old), codex_parent_digest(&new));
        new.events[0].input_tokens -= 1;
        new.compaction_history.insert("response".into(), None);
        assert!(!codex_parent_append_preserves_forks(&old, &new, &[fork]));
        new.compaction_history.clear();
        new.meta_session_id = Some("other".into());
        assert!(!codex_parent_append_preserves_forks(&old, &new, &[fork]));
    }

    #[test]
    fn order_sensitive_detection_finds_only_shared_session_hashes() {
        fn meta(hash: u64, len: usize) -> CodexFileMeta {
            CodexFileMeta {
                order: 0,
                meta_session_id: None,
                raw_session_id: String::new(),
                parent_id: None,
                meta_timestamp: None,
                parent_digest: [0; 32],
                volatile: false,
                dependencies: vec![CodexDependency::SessionHash(hash, len)],
                sessions: BTreeSet::new(),
            }
        }
        let files = HashMap::from([
            ("a".to_owned(), meta(1, 4)),
            ("b".to_owned(), meta(1, 4)),
            ("c".to_owned(), meta(1, 5)),
        ]);
        let sensitive = codex_order_sensitive_files(&files, None);
        assert_eq!(
            sensitive,
            std::collections::HashSet::from(["a".to_owned(), "b".to_owned()])
        );
        let scope = std::collections::HashSet::from(["a".to_owned(), "c".to_owned()]);
        assert!(codex_order_sensitive_files(&files, Some(&scope)).is_empty());
    }

    #[test]
    fn codex_dependencies_follow_raw_parent_changes_without_siblings_or_grandchildren() {
        fn meta(
            id: Option<&str>,
            parent: Option<&str>,
            deps: Vec<CodexDependency>,
        ) -> CodexFileMeta {
            CodexFileMeta {
                order: 0,
                meta_session_id: id.map(str::to_owned),
                raw_session_id: String::new(),
                parent_id: parent.map(str::to_owned),
                meta_timestamp: None,
                parent_digest: [0; 32],
                volatile: false,
                dependencies: deps,
                sessions: BTreeSet::new(),
            }
        }
        let response = |id: &str| CodexDependency::Response(id.to_owned());
        let session = |id: &str| CodexDependency::Session(id.to_owned());
        let old = HashMap::from([("edited".to_owned(), meta(Some("old"), None, vec![]))]);
        let new = HashMap::from([
            ("edited".to_owned(), meta(Some("new"), None, vec![])),
            (
                "old-child".to_owned(),
                meta(Some("child"), Some("old"), vec![response("r")]),
            ),
            ("grandchild".to_owned(), meta(None, Some("child"), vec![])),
            (
                "response-peer".to_owned(),
                meta(None, None, vec![response("r"), session("normalized")]),
            ),
            (
                "normalized-peer".to_owned(),
                meta(
                    None,
                    None,
                    vec![session("normalized"), CodexDependency::SessionHash(9, 3)],
                ),
            ),
            (
                "hash-peer".to_owned(),
                meta(None, None, vec![CodexDependency::SessionHash(9, 3)]),
            ),
            ("new-child".to_owned(), meta(None, Some("new"), vec![])),
            (
                "unrelated".to_owned(),
                meta(None, None, vec![response("other")]),
            ),
        ]);
        let changed = std::collections::HashSet::from(["edited".to_owned()]);
        let affected = codex_affected(&old, &new, &changed, None);
        for key in [
            "edited",
            "old-child",
            "response-peer",
            "normalized-peer",
            "hash-peer",
            "new-child",
        ] {
            assert!(affected.contains(key), "missing {key}");
        }
        assert!(!affected.contains("grandchild"));
        assert!(!affected.contains("unrelated"));
        let suppressed = codex_affected(&old, &new, &changed, Some(("edited", "new")));
        assert!(suppressed.contains("old-child"));
        assert!(!suppressed.contains("new-child"));

        let siblings = HashMap::from([
            ("parent".to_owned(), meta(Some("root"), None, vec![])),
            (
                "changed-child".to_owned(),
                meta(Some("child"), Some("root"), vec![]),
            ),
            ("sibling".to_owned(), meta(None, Some("root"), vec![])),
            ("grandchild".to_owned(), meta(None, Some("child"), vec![])),
        ]);
        let affected = codex_affected(
            &HashMap::new(),
            &siblings,
            &std::collections::HashSet::from(["changed-child".to_owned()]),
            None,
        );
        assert!(affected.contains("changed-child"));
        assert!(affected.contains("grandchild"));
        assert!(!affected.contains("parent"));
        assert!(!affected.contains("sibling"));
    }
}
