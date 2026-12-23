use std::{
    collections::{HashMap, HashSet},
    path::{Path, PathBuf},
    thread,
};

#[cfg(test)]
use std::cell::RefCell;

use serde_json::Value;

use crate::{CodexRawUsage, TimestampMs, chunk_file_indexes_by_size, parse_ts_timestamp};

use super::{
    parser::{codex_value_timestamp, visit_codex_session_file_with_compaction_history},
    reader::{open_rollout_reader, uncompressed_rollout_path},
};

#[cfg(test)]
#[derive(Debug, Eq, PartialEq)]
pub(super) enum ObservedFileRead {
    MetadataProbe(PathBuf),
    ParentUsage(PathBuf),
}

#[cfg(test)]
thread_local! {
    static OBSERVED_FILE_READS: RefCell<Vec<ObservedFileRead>> = const { RefCell::new(Vec::new()) };
}

#[cfg(test)]
pub(super) fn take_observed_file_reads() -> Vec<PathBuf> {
    take_observed_file_read_events()
        .into_iter()
        .map(|read| match read {
            ObservedFileRead::MetadataProbe(path) | ObservedFileRead::ParentUsage(path) => path,
        })
        .collect()
}

#[cfg(test)]
pub(super) fn take_observed_file_read_events() -> Vec<ObservedFileRead> {
    OBSERVED_FILE_READS.with(|paths| std::mem::take(&mut *paths.borrow_mut()))
}

fn observe_metadata_probe(path: &Path) {
    #[cfg(test)]
    {
        OBSERVED_FILE_READS.with(|paths| {
            paths
                .borrow_mut()
                .push(ObservedFileRead::MetadataProbe(path.to_path_buf()));
        });
    }
    #[cfg(not(test))]
    {
        let _ = path;
    }
}

fn observe_parent_usage(path: &Path) {
    #[cfg(test)]
    {
        OBSERVED_FILE_READS.with(|paths| {
            paths
                .borrow_mut()
                .push(ObservedFileRead::ParentUsage(path.to_path_buf()));
        });
    }
    #[cfg(not(test))]
    {
        let _ = path;
    }
}

pub(super) struct CodexReplayPlan {
    parent_by_child: HashMap<PathBuf, ParentReplay>,
    usage_by_parent: HashMap<PathBuf, ParentUsage>,
}

struct ParentReplay {
    /// `None` when the referenced parent log is not part of the scanned files.
    path: Option<PathBuf>,
    forked_at: Option<TimestampMs>,
}

struct ParentUsage {
    timestamps: Vec<Option<TimestampMs>>,
    usage: Vec<CodexRawUsage>,
    compactions: HashMap<String, Option<TimestampMs>>,
}

impl CodexReplayPlan {
    pub(super) fn new<'a>(
        groups: impl IntoIterator<Item = (&'a Path, &'a [PathBuf])>,
        single_thread: bool,
    ) -> Self {
        let files = collect_replay_files(groups);
        let metadata = read_session_metadata(&files, single_thread);
        let files_by_session_id = index_session_paths(&files, &metadata);
        let parent_by_child = build_parent_replays(&files, metadata, &files_by_session_id);
        let parent_paths = parent_by_child
            .values()
            .filter_map(|parent| parent.path.clone())
            .collect::<HashSet<_>>();
        let parents = files
            .iter()
            .filter(|(path, _)| parent_paths.contains(path))
            .cloned()
            .collect::<Vec<_>>();

        Self {
            parent_by_child,
            usage_by_parent: read_parent_usage(&parents, single_thread),
        }
    }

    pub(super) fn for_bounded_files<'a>(
        children: impl IntoIterator<Item = (&'a Path, &'a [PathBuf])>,
        available_files: impl IntoIterator<Item = (&'a Path, &'a [PathBuf])>,
        single_thread: bool,
    ) -> Self {
        let children = collect_replay_files(children);
        let available_files = collect_replay_files(available_files);
        let child_metadata = read_session_metadata(&children, single_thread);
        let needed_parents: HashSet<String> = child_metadata
            .iter()
            .filter_map(|metadata| metadata.parent_id.clone())
            .collect();
        if needed_parents.is_empty() {
            return Self {
                parent_by_child: HashMap::new(),
                usage_by_parent: HashMap::new(),
            };
        }

        let mut metadata_by_path: HashMap<PathBuf, CodexSessionMetadata> =
            HashMap::with_capacity(children.len() + needed_parents.len());
        for ((path, _), metadata) in children.iter().zip(&child_metadata) {
            metadata_by_path
                .entry(path.clone())
                .or_insert_with(|| metadata.clone());
        }

        // Fast path: match parent_id against UUID suffixes in rollout filenames
        // (`rollout-...-<uuid>.jsonl[.zst]`) before scanning metadata across
        // thousands of archived `.jsonl.zst` files.
        let uuid_candidates: Vec<(PathBuf, &Path)> = available_files
            .iter()
            .filter(|(path, _)| !metadata_by_path.contains_key(path))
            .filter(|(path, _)| {
                extract_rollout_uuid(path)
                    .is_some_and(|uuid| needed_parents.contains(uuid.as_str()))
            })
            .cloned()
            .collect();
        if !uuid_candidates.is_empty() {
            let candidate_metadata = read_session_metadata(&uuid_candidates, single_thread);
            for ((path, _), metadata) in uuid_candidates.into_iter().zip(candidate_metadata) {
                metadata_by_path.entry(path).or_insert(metadata);
            }
        }

        let mut files_by_session_id =
            index_probed_session_paths(&available_files, &metadata_by_path);
        let all_resolved = children
            .iter()
            .zip(&child_metadata)
            .all(|((child, _), meta)| {
                meta.parent_id.as_deref().is_none_or(|parent_id| {
                    first_non_child_path(&files_by_session_id, parent_id, child).is_some()
                })
            });

        // Fallback: if any referenced parent_id did not match a filename UUID
        // (e.g. non-UUID filenames or missing parent), scan the remaining
        // available files to preserve exact discovery order and parity.
        if !all_resolved {
            let remaining: Vec<(PathBuf, &Path)> = available_files
                .iter()
                .filter(|(path, _)| !metadata_by_path.contains_key(path))
                .cloned()
                .collect();
            if !remaining.is_empty() {
                let remaining_metadata = read_session_metadata(&remaining, single_thread);
                for ((path, _), metadata) in remaining.into_iter().zip(remaining_metadata) {
                    metadata_by_path.entry(path).or_insert(metadata);
                }
                files_by_session_id =
                    index_probed_session_paths(&available_files, &metadata_by_path);
            }
        }

        let parent_by_child = build_parent_replays(&children, child_metadata, &files_by_session_id);
        let parent_paths = parent_by_child
            .values()
            .filter_map(|parent| parent.path.clone())
            .collect::<HashSet<_>>();
        let parents = available_files
            .iter()
            .filter(|(path, _)| parent_paths.contains(path))
            .cloned()
            .collect::<Vec<_>>();

        Self {
            parent_by_child,
            usage_by_parent: read_parent_usage(&parents, single_thread),
        }
    }

    /// Usage history that `child` replayed from the session it forked from.
    ///
    /// Returns `None` for sessions that are not forks. Forked sessions whose
    /// parent log is unavailable return an empty slice, which tells the parser
    /// to fall back to the rewritten-second heuristic.
    pub(super) fn replay_prefix(&self, child: &Path) -> Option<&[CodexRawUsage]> {
        let parent = self.parent_by_child.get(child)?;
        let Some(stream) = parent
            .path
            .as_ref()
            .and_then(|path| self.usage_by_parent.get(path))
        else {
            return Some(&[]);
        };
        // Usage the parent recorded after the fork was never replayed, so it must
        // not mask the child's own events.
        let replay_len = parent.forked_at.map_or(stream.usage.len(), |forked_at| {
            stream
                .timestamps
                .iter()
                .position(|timestamp| timestamp.is_some_and(|timestamp| timestamp > forked_at))
                .unwrap_or(stream.usage.len())
        });
        Some(&stream.usage[..replay_len])
    }

    /// Recognizes copied compaction requests even when date filtering excludes
    /// their parent from the report. Requests after the fork stay countable.
    pub(super) fn is_replayed_compaction(&self, child: &Path, response_id: Option<&str>) -> bool {
        let Some(response_id) = response_id else {
            return false;
        };
        let Some(parent) = self.parent_by_child.get(child) else {
            return false;
        };
        let Some(timestamp) = parent
            .path
            .as_ref()
            .and_then(|path| self.usage_by_parent.get(path))
            .and_then(|stream| stream.compactions.get(response_id))
        else {
            return false;
        };
        parent
            .forked_at
            .is_none_or(|forked_at| timestamp.is_none_or(|timestamp| timestamp <= forked_at))
    }
}

fn index_session_paths(
    files: &[(PathBuf, &Path)],
    metadata: &[CodexSessionMetadata],
) -> HashMap<String, Vec<PathBuf>> {
    let mut files_by_session_id = HashMap::<String, Vec<PathBuf>>::with_capacity(files.len());
    for ((path, _), metadata) in files.iter().zip(metadata) {
        if let Some(session_id) = metadata.session_id.as_deref() {
            files_by_session_id
                .entry(session_id.to_string())
                .or_default()
                .push(path.clone());
        }
    }
    files_by_session_id
}

fn index_probed_session_paths(
    files: &[(PathBuf, &Path)],
    metadata_by_path: &HashMap<PathBuf, CodexSessionMetadata>,
) -> HashMap<String, Vec<PathBuf>> {
    let mut files_by_session_id =
        HashMap::<String, Vec<PathBuf>>::with_capacity(metadata_by_path.len());
    for (path, _) in files {
        if let Some(session_id) = metadata_by_path
            .get(path)
            .and_then(|metadata| metadata.session_id.as_deref())
        {
            files_by_session_id
                .entry(session_id.to_string())
                .or_default()
                .push(path.clone());
        }
    }
    files_by_session_id
}

fn extract_rollout_uuid(path: &Path) -> Option<String> {
    let plain = uncompressed_rollout_path(path);
    let stem = plain.file_stem()?.to_str()?;
    let bytes = stem.as_bytes();
    if bytes.len() < 36 {
        return None;
    }
    let start = bytes.len() - 36;
    if start > 0 && bytes[start - 1] != b'-' {
        return None;
    }
    let candidate = &stem[start..];
    let is_uuid = candidate
        .bytes()
        .enumerate()
        .all(|(index, byte)| match index {
            8 | 13 | 18 | 23 => byte == b'-',
            _ => byte.is_ascii_hexdigit(),
        });
    is_uuid.then(|| candidate.to_string())
}

fn build_parent_replays(
    children: &[(PathBuf, &Path)],
    metadata: impl IntoIterator<Item = CodexSessionMetadata>,
    files_by_session_id: &HashMap<String, Vec<PathBuf>>,
) -> HashMap<PathBuf, ParentReplay> {
    children
        .iter()
        .zip(metadata)
        .filter_map(|((child, _), metadata)| {
            let parent_id = metadata.parent_id.as_deref()?;
            Some((
                child.clone(),
                ParentReplay {
                    path: first_non_child_path(files_by_session_id, parent_id, child),
                    forked_at: metadata.timestamp,
                },
            ))
        })
        .collect()
}

fn first_non_child_path(
    files_by_session_id: &HashMap<String, Vec<PathBuf>>,
    parent_id: &str,
    child: &Path,
) -> Option<PathBuf> {
    files_by_session_id
        .get(parent_id)?
        .iter()
        .find(|candidate| candidate.as_path() != child)
        .cloned()
}

fn collect_replay_files<'a>(
    groups: impl IntoIterator<Item = (&'a Path, &'a [PathBuf])>,
) -> Vec<(PathBuf, &'a Path)> {
    groups
        .into_iter()
        .flat_map(|(sessions_dir, files)| {
            files.iter().map(move |path| (path.clone(), sessions_dir))
        })
        .collect()
}

fn replay_worker_count(files: usize, single_thread: bool) -> usize {
    if single_thread || files <= 1 {
        return 1;
    }
    thread::available_parallelism()
        .map(usize::from)
        .unwrap_or(1)
        .min(files)
}

fn read_session_metadata(
    files: &[(PathBuf, &Path)],
    single_thread: bool,
) -> Vec<CodexSessionMetadata> {
    let worker_count = replay_worker_count(files.len(), single_thread);
    if worker_count <= 1 {
        return files
            .iter()
            .map(|(path, _)| read_codex_session_metadata(path))
            .collect();
    }
    // Every file costs one open plus one line, so split by count instead of by
    // size, and keep chunks in order so duplicate session ids resolve the same
    // way as the single-threaded pass.
    let chunk_size = files.len().div_ceil(worker_count);
    thread::scope(|scope| {
        files
            .chunks(chunk_size)
            .map(|chunk| {
                scope.spawn(|| {
                    chunk
                        .iter()
                        .map(|(path, _)| read_codex_session_metadata(path))
                        .collect::<Vec<_>>()
                })
            })
            .collect::<Vec<_>>()
            .into_iter()
            .flat_map(|handle| {
                handle
                    .join()
                    .expect("codex replay metadata worker panicked")
            })
            .collect()
    })
}

fn read_parent_usage(
    parents: &[(PathBuf, &Path)],
    single_thread: bool,
) -> HashMap<PathBuf, ParentUsage> {
    if parents.is_empty() {
        return HashMap::new();
    }
    let worker_count = replay_worker_count(parents.len(), single_thread);
    if worker_count <= 1 {
        return parents
            .iter()
            .map(|(path, sessions_dir)| read_parent_usage_file(path, sessions_dir))
            .collect();
    }
    let paths = parents
        .iter()
        .map(|(path, _)| path.clone())
        .collect::<Vec<_>>();
    let chunks = chunk_file_indexes_by_size(&paths, worker_count);
    thread::scope(|scope| {
        chunks
            .into_iter()
            .map(|chunk| {
                scope.spawn(move || {
                    chunk
                        .into_iter()
                        .map(|index| {
                            let (path, sessions_dir) = &parents[index];
                            read_parent_usage_file(path, sessions_dir)
                        })
                        .collect::<Vec<_>>()
                })
            })
            .collect::<Vec<_>>()
            .into_iter()
            .flat_map(|handle| handle.join().expect("codex replay worker panicked"))
            .collect()
    })
}

fn read_parent_usage_file(path: &Path, sessions_dir: &Path) -> (PathBuf, ParentUsage) {
    (path.to_path_buf(), read_usage_events(sessions_dir, path))
}

fn read_usage_events(sessions_dir: &Path, path: &Path) -> ParentUsage {
    observe_parent_usage(path);
    let mut stream = ParentUsage {
        timestamps: Vec::new(),
        usage: Vec::new(),
        compactions: HashMap::new(),
    };
    let ParentUsage {
        timestamps,
        usage,
        compactions,
    } = &mut stream;
    let _ = visit_codex_session_file_with_compaction_history(
        sessions_dir,
        path,
        None,
        Some(compactions),
        |event| {
            // Response IDs deduplicate compactions independently of this normal
            // token-count prefix, including when a fork omits compaction records.
            if event.response_id.is_some() {
                return Ok(());
            }
            timestamps.push(parse_ts_timestamp(&event.timestamp));
            usage.push(event.raw_usage());
            Ok(())
        },
    );
    stream
}

#[derive(Clone, Default)]
struct CodexSessionMetadata {
    session_id: Option<String>,
    parent_id: Option<String>,
    timestamp: Option<TimestampMs>,
}

fn read_codex_session_metadata(path: &Path) -> CodexSessionMetadata {
    observe_metadata_probe(path);
    let Ok((mut reader, _)) = open_rollout_reader(path) else {
        return CodexSessionMetadata::default();
    };
    let mut line = String::new();
    let Ok(bytes_read) = reader.read_line(&mut line) else {
        return CodexSessionMetadata::default();
    };
    if bytes_read == 0 {
        return CodexSessionMetadata::default();
    }
    let Ok(value) = serde_json::from_str::<Value>(&line) else {
        return CodexSessionMetadata::default();
    };
    let payload = (value.get("type").and_then(Value::as_str) == Some("session_meta"))
        .then_some(value.get("payload"))
        .flatten();
    CodexSessionMetadata {
        timestamp: codex_value_timestamp(value.get("timestamp")),
        session_id: payload
            .and_then(|payload| payload.get("id"))
            .and_then(Value::as_str)
            .map(str::to_string),
        parent_id: payload
            .and_then(|payload| payload.get("forked_from_id"))
            .and_then(Value::as_str)
            .or_else(|| {
                payload
                    .and_then(|payload| {
                        payload.pointer("/source/subagent/thread_spawn/parent_thread_id")
                    })
                    .and_then(Value::as_str)
            })
            .filter(|parent_id| !parent_id.is_empty())
            .map(str::to_string),
    }
}
