//! Shared filesystem-stamp and directory-tree digest helpers for in-memory
//! read/collector caches.

use std::fs;
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use sha2::{Digest, Sha256};

/// A file modified this recently may change again within the same timestamp
/// tick on coarse filesystems, so caches re-read it instead of trusting its stamp.
pub(crate) const TRUST_AFTER: Duration = Duration::from_secs(2);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct FileStamp {
    pub len: u64,
    pub modified: SystemTime,
    #[cfg(unix)]
    pub ino: u64,
}

impl FileStamp {
    pub(crate) fn from_metadata(meta: &fs::Metadata) -> Option<Self> {
        let modified = meta.modified().ok()?;
        Some(Self {
            len: meta.len(),
            modified,
            #[cfg(unix)]
            ino: {
                use std::os::unix::fs::MetadataExt;
                meta.ino()
            },
        })
    }

    pub(crate) fn for_path(path: &Path) -> Option<Self> {
        fs::metadata(path)
            .ok()
            .as_ref()
            .and_then(Self::from_metadata)
    }

    pub(crate) fn is_trusted(&self, now: SystemTime, trust_after: Duration) -> bool {
        if trust_after.is_zero() {
            return true;
        }
        now.duration_since(self.modified)
            .is_ok_and(|age| age >= trust_after)
    }

    pub(crate) fn feed_digest(&self, hasher: &mut Sha256) {
        hasher.update(self.len.to_le_bytes());
        let nanos = self
            .modified
            .duration_since(UNIX_EPOCH)
            .map_or(0_u128, |delta| delta.as_nanos());
        hasher.update(nanos.to_le_bytes());
        #[cfg(unix)]
        hasher.update(self.ino.to_le_bytes());
    }
}

/// Walk `roots` without following symlinks and compute a deterministic SHA-256
/// fingerprint over all regular files matching `pred` (plus `extra_files`).
///
/// `all_trusted` is `true` only when every matched file's mtime is at least
/// `trust_after` old, preventing stale cache hits across rapid same-second writes.
pub(crate) fn digest_matching_tree(
    roots: &[PathBuf],
    extra_files: &[PathBuf],
    pred: &dyn Fn(&Path) -> bool,
    trust_after: Duration,
) -> ([u8; 32], bool) {
    let now = SystemTime::now();
    let mut entries: Vec<(PathBuf, FileStamp)> = Vec::new();
    let mut stack: Vec<PathBuf> = roots.iter().filter(|root| root.is_dir()).cloned().collect();

    while let Some(dir) = stack.pop() {
        let Ok(read_dir) = fs::read_dir(&dir) else {
            continue;
        };
        for entry in read_dir.flatten() {
            let Ok(file_type) = entry.file_type() else {
                continue;
            };
            let path = entry.path();
            if file_type.is_dir() {
                stack.push(path);
            } else if file_type.is_file()
                && pred(&path)
                && let Ok(meta) = entry.metadata()
                && let Some(stamp) = FileStamp::from_metadata(&meta)
            {
                entries.push((path, stamp));
            }
        }
    }

    for path in extra_files {
        if let Ok(meta) = fs::symlink_metadata(path)
            && meta.file_type().is_file()
            && let Some(stamp) = FileStamp::from_metadata(&meta)
        {
            entries.push((path.clone(), stamp));
        }
    }

    entries.sort_by(|left, right| left.0.cmp(&right.0));
    entries.dedup_by(|left, right| left.0 == right.0);

    let mut hasher = Sha256::new();
    let mut all_trusted = true;
    for (path, stamp) in &entries {
        if !stamp.is_trusted(now, trust_after) {
            all_trusted = false;
        }
        let bytes = path.as_os_str().as_encoded_bytes();
        hasher.update((bytes.len() as u64).to_le_bytes());
        hasher.update(bytes);
        stamp.feed_digest(&mut hasher);
    }
    (hasher.finalize().into(), all_trusted)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU64, Ordering};

    #[test]
    fn digest_detects_modifications_creations_and_trust_age() {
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
            "vc-fingerprint-{}-{nanos}-{nonce}",
            std::process::id()
        ));
        let mut builder = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        builder.create(&root).expect("private temp dir");

        let sub = root.join("nested");
        fs::create_dir_all(&sub).unwrap();
        let file = sub.join("a.jsonl");
        fs::write(&file, "{}\n").unwrap();

        let (d_fresh, trusted_fresh) = digest_matching_tree(
            std::slice::from_ref(&root),
            &[],
            &|p| p.extension().and_then(|e| e.to_str()) == Some("jsonl"),
            TRUST_AFTER,
        );
        assert!(!trusted_fresh);

        let old = SystemTime::now() - Duration::from_secs(10);
        fs::File::options()
            .write(true)
            .open(&file)
            .unwrap()
            .set_modified(old)
            .unwrap();
        let (d_old, trusted_old) = digest_matching_tree(
            std::slice::from_ref(&root),
            &[],
            &|p| p.extension().and_then(|e| e.to_str()) == Some("jsonl"),
            TRUST_AFTER,
        );
        assert!(trusted_old);
        assert_ne!(d_fresh, d_old);

        fs::write(&file, "{}\n{}\n").unwrap();
        let (d_modified, trusted_modified) = digest_matching_tree(
            std::slice::from_ref(&root),
            &[],
            &|p| p.extension().and_then(|e| e.to_str()) == Some("jsonl"),
            TRUST_AFTER,
        );
        assert!(!trusted_modified);
        assert_ne!(d_old, d_modified);

        fs::remove_dir_all(root).ok();
    }
}
