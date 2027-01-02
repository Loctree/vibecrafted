//! Manifest-backed scaffold artifact contract shared by the doctor and server.

use std::collections::{BTreeMap, BTreeSet};
use std::fmt;
use std::fs::{self, OpenOptions};
use std::io::{self, Write};
use std::path::{Component, Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};

use chrono::Utc;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

pub const SCAFFOLD_SCHEMA_VERSION: &str = "1";
pub const SCAFFOLD_EXPORT_SCHEMA_VERSION: &str = "vibecrafted.scaffold-export.v1";
pub const SCAFFOLD_MANIFEST_SCHEMA_JSON: &str =
    include_str!("../schema/scaffold-manifest-v1.schema.json");

#[derive(Debug)]
pub enum ScaffoldError {
    Io(io::Error),
    Json(serde_json::Error),
    InvalidManifest { message: String },
    SelectionRequired { plan_ids: Vec<String> },
    ArtifactNotFound { id: String },
    Conflict { expected: String, actual: String },
    ReadOnly { message: String },
    UnsafePath { message: String },
}

impl fmt::Display for ScaffoldError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Io(error) => write!(formatter, "{error}"),
            Self::Json(error) => write!(formatter, "{error}"),
            Self::InvalidManifest { message }
            | Self::ReadOnly { message }
            | Self::UnsafePath { message } => formatter.write_str(message),
            Self::SelectionRequired { plan_ids } => write!(
                formatter,
                "scaffold plan selection required; available plans: {}",
                plan_ids.join(", ")
            ),
            Self::ArtifactNotFound { id } => write!(formatter, "artifact id not found: {id}"),
            Self::Conflict { expected, actual } => write!(
                formatter,
                "artifact changed since load (expected {expected}, actual {actual})"
            ),
        }
    }
}

impl std::error::Error for ScaffoldError {}

impl From<io::Error> for ScaffoldError {
    fn from(error: io::Error) -> Self {
        Self::Io(error)
    }
}

impl From<serde_json::Error> for ScaffoldError {
    fn from(error: serde_json::Error) -> Self {
        Self::Json(error)
    }
}

pub type ScaffoldResult<T> = Result<T, ScaffoldError>;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum ScaffoldArtifactRole {
    Driver,
    WaveAtlas,
    Dispatch,
    Brief,
    DesignDoc,
    Traceability,
    Tracker,
    Falsification,
    Report,
    Other,
}

impl ScaffoldArtifactRole {
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Driver => "driver",
            Self::WaveAtlas => "wave-atlas",
            Self::Dispatch => "dispatch",
            Self::Brief => "brief",
            Self::DesignDoc => "design-doc",
            Self::Traceability => "traceability",
            Self::Tracker => "tracker",
            Self::Falsification => "falsification",
            Self::Report => "report",
            Self::Other => "other",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScaffoldArtifactDeclaration {
    pub id: String,
    pub role: ScaffoldArtifactRole,
    pub path: String,
    pub editable: bool,
    pub required: bool,
    #[serde(default)]
    pub dependencies: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScaffoldManifest {
    pub schema_version: String,
    pub plan_id: String,
    pub org: String,
    pub repo: String,
    pub day: String,
    pub artifacts: Vec<ScaffoldArtifactDeclaration>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScaffoldPlanSummary {
    pub plan_id: String,
    pub org: String,
    pub repo: String,
    pub day: String,
    pub plan_root: String,
    pub artifact_count: usize,
    pub legacy_read_only: bool,
}

/// A `manifest.json` that looked like a scaffold plan path but failed parse/identity.
///
/// Catalog surfaces must show these — silent skip is how plans "vanish" from
/// `/scaffold` (classic failure: illegal role string e.g. `"mission"` instead of
/// `"other"` for `MISSION.md`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScaffoldCatalogSkip {
    pub plan_root: String,
    pub reason: String,
    /// Best-effort guess from path segments when manifest is unreadable.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub guessed_plan_id: Option<String>,
}

/// Full catalog for operator UIs: valid plans + skipped (invalid) roots.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
pub struct ScaffoldCatalog {
    pub plans: Vec<ScaffoldPlanSummary>,
    pub skipped: Vec<ScaffoldCatalogSkip>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
pub struct ScaffoldCheckpoint {
    pub artifact_id: String,
    pub approved: bool,
    pub note: String,
    pub updated_at: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScaffoldArtifact {
    pub id: String,
    pub title: String,
    pub role: ScaffoldArtifactRole,
    pub path: String,
    pub relative_path: String,
    pub editable: bool,
    pub required: bool,
    pub content: String,
    pub content_hash: String,
    pub bytes: usize,
    pub modified_at: String,
    pub checkpoint: ScaffoldCheckpoint,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScaffoldWorkspace {
    pub org: String,
    pub repo: String,
    pub day: String,
    pub plan_id: String,
    pub plan_root: String,
    pub legacy_read_only: bool,
    pub changes_path: String,
    pub checkpoints_path: String,
    pub artifacts: Vec<ScaffoldArtifact>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScaffoldExportArtifact {
    pub id: String,
    pub role: ScaffoldArtifactRole,
    pub relative_path: String,
    pub editable: bool,
    pub required: bool,
    pub content: String,
    pub content_hash: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScaffoldExportBundle {
    pub schema_version: String,
    pub exported_at: String,
    pub manifest: ScaffoldManifest,
    pub artifacts: Vec<ScaffoldExportArtifact>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScaffoldArtifactPatch {
    pub artifact_id: String,
    pub content: String,
    pub expected_hash: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScaffoldCheckpointPatch {
    pub artifact_id: String,
    pub approved: bool,
    pub note: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScaffoldStatusPatch {
    pub artifact_id: String,
    pub expected_hash: String,
    #[serde(default)]
    pub item_id: Option<String>,
    #[serde(default)]
    pub item_index: Option<usize>,
    pub status: String,
    #[serde(default)]
    pub note: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScaffoldChange {
    pub ts: String,
    pub plan_id: String,
    pub artifact_id: String,
    pub relative_path: String,
    pub role: ScaffoldArtifactRole,
    pub action: String,
    pub bytes: usize,
    pub checkpointed: bool,
    pub note: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScaffoldDoctorError {
    /// Stable machine code, e.g. `driver_contract`, `frontmatter_missing`.
    pub code: String,
    /// Acceptance-rule id R1..R12 when the code maps to the skill gate.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub rule: Option<String>,
    pub artifact_id: Option<String>,
    /// Relative path inside the plan root when known.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub path: Option<String>,
    pub message: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScaffoldDoctorReport {
    pub valid: bool,
    pub plan_id: String,
    pub plan_root: String,
    pub artifact_ids: Vec<String>,
    pub errors: Vec<ScaffoldDoctorError>,
}

impl ScaffoldDoctorReport {
    /// Whether the editor can safely construct a workspace from this report.
    ///
    /// Contract-quality findings remain visible without making the artifact
    /// package unreadable. Structural/path failures fail closed.
    #[must_use]
    pub fn workspace_reviewable(&self) -> bool {
        !self.errors.iter().any(workspace_fatal_error)
    }
}

/// Delivery-verifier command inventoried from a brief Gates section.
///
/// C4 only collects these. C5 is the execution owner — do not run them here.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScaffoldVerifierProbe {
    pub artifact_id: String,
    pub path: String,
    pub command: String,
}

/// Canonical 12 brief section markers (heading-substring, case-insensitive).
/// Matches vc-scaffold Phase 5 + the fixture convention (Verification as #6).
const BRIEF_SECTIONS: &[&str] = &[
    "mission",
    "context",
    "files",
    "acceptance",
    "gates",
    "verification",
    "out of scope",
    "living tree",
    "loctree",
    "recovery",
    "branch",
    "report",
];

const FRONTMATTER_REQUIRED: &[&str] =
    &["plan_id", "session_id", "role", "agent", "date", "project"];

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
struct CheckpointStore {
    #[serde(default)]
    artifacts: BTreeMap<String, ScaffoldCheckpoint>,
}

#[derive(Debug, Clone)]
pub struct ScaffoldArtifactStore {
    home: PathBuf,
}

impl ScaffoldArtifactStore {
    #[must_use]
    pub fn new(home: impl Into<PathBuf>) -> Self {
        Self { home: home.into() }
    }

    fn day_root(&self, org: &str, repo: &str, day: &str) -> ScaffoldResult<PathBuf> {
        validate_path_segment(org, "org")?;
        validate_path_segment(repo, "repo")?;
        validate_path_segment(day, "day")?;
        Ok(self.home.join("artifacts").join(org).join(repo).join(day))
    }

    fn plan_root(
        &self,
        org: &str,
        repo: &str,
        day: &str,
        plan_id: &str,
    ) -> ScaffoldResult<PathBuf> {
        validate_path_segment(plan_id, "plan_id")?;
        Ok(self.day_root(org, repo, day)?.join("plans").join(plan_id))
    }

    pub fn plans(
        &self,
        org: &str,
        repo: &str,
        day: &str,
    ) -> ScaffoldResult<Vec<ScaffoldPlanSummary>> {
        let plans_root = self.day_root(org, repo, day)?.join("plans");
        let mut plans = Vec::new();
        let Ok(entries) = fs::read_dir(plans_root) else {
            return Ok(plans);
        };
        for entry in entries.flatten() {
            let root = entry.path();
            if !entry.file_type().is_ok_and(|kind| kind.is_dir())
                || !root.join("manifest.json").is_file()
            {
                continue;
            }
            let Ok(manifest) = read_manifest(&root) else {
                continue;
            };
            if manifest.org != org || manifest.repo != repo || manifest.day != day {
                continue;
            }
            plans.push(ScaffoldPlanSummary {
                plan_id: manifest.plan_id,
                org: org.to_string(),
                repo: repo.to_string(),
                day: day.to_string(),
                plan_root: root.display().to_string(),
                artifact_count: manifest.artifacts.len(),
                legacy_read_only: false,
            });
        }
        plans.sort_by(|left, right| left.plan_id.cmp(&right.plan_id));
        Ok(plans)
    }

    /// Every valid manifest-backed scaffold plan visible to the runtime.
    ///
    /// The artifacts tree can also contain unrelated `manifest.json` files
    /// (for example Loctree context atlases). Those are deliberately ignored:
    /// this catalog is scaffold truth, not a filename census.
    ///
    /// Prefer [`Self::catalog_detailed`] when the UI must surface parse failures
    /// (silent skip is how operators lose plans).
    #[must_use]
    pub fn catalog(&self) -> Vec<ScaffoldPlanSummary> {
        self.catalog_detailed().plans
    }

    /// Valid plans plus roots that look like scaffold plans but failed to load.
    #[must_use]
    pub fn catalog_detailed(&self) -> ScaffoldCatalog {
        let mut manifest_paths = Vec::new();
        collect_scaffold_manifest_paths(&self.home.join("artifacts"), &mut manifest_paths);
        let mut plans = Vec::new();
        let mut skipped = Vec::new();
        for path in manifest_paths {
            let Some(root) = path.parent() else {
                continue;
            };
            match read_manifest(root) {
                Ok(manifest) => {
                    if let Err(message) = validate_plan_root_identity(root, &manifest) {
                        skipped.push(ScaffoldCatalogSkip {
                            plan_root: root.display().to_string(),
                            reason: message,
                            guessed_plan_id: Some(manifest.plan_id),
                        });
                        continue;
                    }
                    plans.push(ScaffoldPlanSummary {
                        plan_id: manifest.plan_id,
                        org: manifest.org,
                        repo: manifest.repo,
                        day: manifest.day,
                        plan_root: root.display().to_string(),
                        artifact_count: manifest.artifacts.len(),
                        legacy_read_only: false,
                    });
                }
                Err(error) => {
                    // `collect_scaffold_manifest_paths` only walks …/plans/<id>/manifest.json,
                    // so failures here are broken scaffold packages — never silent.
                    skipped.push(ScaffoldCatalogSkip {
                        plan_root: root.display().to_string(),
                        reason: format!(
                            "manifest unreadable: {error} — check schema_version, plan_id/org/repo/day, and role enum (driver|wave-atlas|dispatch|brief|design-doc|traceability|tracker|falsification|report|other). Note: use role \"other\" for MISSION.md — \"mission\" is not a valid manifest role."
                        ),
                        guessed_plan_id: path
                            .parent()
                            .and_then(|p| p.file_name())
                            .map(|n| n.to_string_lossy().into_owned()),
                    });
                }
            }
        }
        plans.sort_by(|left, right| {
            right
                .day
                .cmp(&left.day)
                .then_with(|| left.org.cmp(&right.org))
                .then_with(|| left.repo.cmp(&right.repo))
                .then_with(|| left.plan_id.cmp(&right.plan_id))
        });
        skipped.sort_by(|left, right| left.plan_root.cmp(&right.plan_root));
        ScaffoldCatalog { plans, skipped }
    }

    pub fn latest_workspace(&self) -> ScaffoldResult<ScaffoldWorkspace> {
        let plans = self.catalog();
        if plans.len() != 1 {
            let plan_ids = plans.into_iter().map(|plan| plan.plan_id).collect();
            return Err(ScaffoldError::SelectionRequired { plan_ids });
        }
        let plan = &plans[0];
        self.workspace(&plan.org, &plan.repo, &plan.day, Some(&plan.plan_id))
    }

    /// Cheap structural verdict used by catalog surfaces.
    ///
    /// This intentionally avoids the full doctor/content pass. The editor
    /// reads and validates content only after an operator selects one plan.
    #[must_use]
    pub fn is_plan_reviewable(&self, org: &str, repo: &str, day: &str, plan_id: &str) -> bool {
        let Ok(root) = self.plan_root(org, repo, day, plan_id) else {
            return false;
        };
        let Ok(manifest) = read_manifest(&root) else {
            return false;
        };
        if validate_identity(&manifest, org, repo, day, plan_id).is_err() {
            return false;
        }

        let mut ids = BTreeSet::new();
        let mut paths = BTreeSet::new();
        manifest.artifacts.iter().all(|artifact| {
            if !ids.insert(&artifact.id) || !paths.insert(&artifact.path) {
                return false;
            }
            let Ok(path) = declared_path(&root, artifact) else {
                return false;
            };
            path.is_file() && (!artifact.editable || !path_has_symlink(&root, &path))
        })
    }

    pub fn workspace(
        &self,
        org: &str,
        repo: &str,
        day: &str,
        plan_id: Option<&str>,
    ) -> ScaffoldResult<ScaffoldWorkspace> {
        let plans = self.plans(org, repo, day)?;
        let selected = match plan_id {
            Some(requested) => plans
                .iter()
                .find(|plan| plan.plan_id == requested)
                .cloned()
                .ok_or_else(|| ScaffoldError::InvalidManifest {
                    message: format!("manifest-backed scaffold plan not found: {requested}"),
                })?,
            None if plans.len() == 1 => plans[0].clone(),
            None if plans.is_empty() => return self.legacy_workspace(org, repo, day),
            None => {
                return Err(ScaffoldError::SelectionRequired {
                    plan_ids: plans.into_iter().map(|plan| plan.plan_id).collect(),
                });
            }
        };
        self.manifest_workspace(org, repo, day, &selected.plan_id)
    }

    /// Export a manifest-backed plan without author-host filesystem identity.
    ///
    /// Artifact paths are always relative. Known host roots inside content are
    /// replaced with stable placeholders; any remaining `/Users/...` or
    /// `/Volumes/...` token fails closed instead of shipping a deceptive bundle.
    pub fn export_bundle(
        &self,
        org: &str,
        repo: &str,
        day: &str,
        plan_id: &str,
        repo_root: Option<&str>,
    ) -> ScaffoldResult<ScaffoldExportBundle> {
        let root = self.plan_root(org, repo, day, plan_id)?;
        let manifest = read_manifest(&root)?;
        validate_identity(&manifest, org, repo, day, plan_id)?;
        let workspace = self.manifest_workspace(org, repo, day, plan_id)?;
        let plan_root = root.display().to_string();
        let home = self.home.display().to_string();
        let mut artifacts = Vec::with_capacity(workspace.artifacts.len());
        for artifact in workspace.artifacts {
            let content =
                portable_scaffold_content(&artifact.content, &plan_root, &home, repo_root);
            if let Some(path) = first_private_absolute_path(&content) {
                return Err(ScaffoldError::UnsafePath {
                    message: format!(
                        "portable export still contains host path {path:?} in artifact {}; pass repo_root when exporting or replace the undeclared host path",
                        artifact.id
                    ),
                });
            }
            artifacts.push(ScaffoldExportArtifact {
                id: artifact.id,
                role: artifact.role,
                relative_path: artifact.relative_path,
                editable: artifact.editable,
                required: artifact.required,
                content_hash: content_hash(content.as_bytes()),
                content,
            });
        }
        Ok(ScaffoldExportBundle {
            schema_version: SCAFFOLD_EXPORT_SCHEMA_VERSION.to_string(),
            exported_at: Utc::now().to_rfc3339(),
            manifest,
            artifacts,
        })
    }

    fn manifest_workspace(
        &self,
        org: &str,
        repo: &str,
        day: &str,
        plan_id: &str,
    ) -> ScaffoldResult<ScaffoldWorkspace> {
        let root = self.plan_root(org, repo, day, plan_id)?;
        let manifest = read_manifest(&root)?;
        validate_identity(&manifest, org, repo, day, plan_id)?;
        let report = validate_manifest_plan(&root, &manifest);
        if report.errors.iter().any(workspace_fatal_error) {
            return Err(ScaffoldError::InvalidManifest {
                message: report
                    .errors
                    .iter()
                    .map(|error| error.message.as_str())
                    .collect::<Vec<_>>()
                    .join("; "),
            });
        }
        let checkpoints = read_checkpoints(&checkpoint_path(&root));
        let mut artifacts = Vec::with_capacity(manifest.artifacts.len());
        for declaration in manifest.artifacts {
            let path = declared_path(&root, &declaration)?;
            let content = fs::read_to_string(&path)?;
            let checkpoint = checkpoints
                .artifacts
                .get(&declaration.id)
                .cloned()
                .unwrap_or_else(|| ScaffoldCheckpoint {
                    artifact_id: declaration.id.clone(),
                    ..ScaffoldCheckpoint::default()
                });
            artifacts.push(ScaffoldArtifact {
                id: declaration.id.clone(),
                title: artifact_title(&declaration.path, declaration.role),
                role: declaration.role,
                path: path.display().to_string(),
                relative_path: declaration.path,
                editable: declaration.editable,
                required: declaration.required,
                bytes: content.len(),
                content_hash: content_hash(content.as_bytes()),
                content,
                modified_at: modified_at(&path),
                checkpoint,
            });
        }
        Ok(ScaffoldWorkspace {
            org: org.to_string(),
            repo: repo.to_string(),
            day: day.to_string(),
            plan_id: plan_id.to_string(),
            plan_root: root.display().to_string(),
            legacy_read_only: false,
            changes_path: changes_path(&root).display().to_string(),
            checkpoints_path: checkpoint_path(&root).display().to_string(),
            artifacts,
        })
    }

    fn legacy_workspace(
        &self,
        org: &str,
        repo: &str,
        day: &str,
    ) -> ScaffoldResult<ScaffoldWorkspace> {
        let root = self.day_root(org, repo, day)?.join("operator");
        if !root.is_dir() {
            return Err(ScaffoldError::InvalidManifest {
                message: "no manifest-backed scaffold plan found".into(),
            });
        }
        let checkpoints = read_checkpoints(&checkpoint_path(&root));
        let mut paths = discover_legacy_paths(&root);
        paths.sort();
        let mut artifacts = Vec::new();
        for path in paths {
            let relative = relative_string(&root, &path)?;
            let content = fs::read_to_string(&path)?;
            let id = legacy_artifact_id(&relative);
            let role = legacy_role(&relative);
            artifacts.push(ScaffoldArtifact {
                checkpoint: checkpoints.artifacts.get(&id).cloned().unwrap_or_default(),
                id,
                title: artifact_title(&relative, role),
                role,
                path: path.display().to_string(),
                relative_path: relative,
                editable: false,
                required: false,
                bytes: content.len(),
                content_hash: content_hash(content.as_bytes()),
                content,
                modified_at: modified_at(&path),
            });
        }
        Ok(ScaffoldWorkspace {
            org: org.to_string(),
            repo: repo.to_string(),
            day: day.to_string(),
            plan_id: "legacy-operator".into(),
            plan_root: root.display().to_string(),
            legacy_read_only: true,
            changes_path: changes_path(&root).display().to_string(),
            checkpoints_path: checkpoint_path(&root).display().to_string(),
            artifacts,
        })
    }

    pub fn doctor(
        &self,
        org: &str,
        repo: &str,
        day: &str,
        plan_id: &str,
    ) -> ScaffoldResult<ScaffoldDoctorReport> {
        self.doctor_with_repo(org, repo, day, plan_id, None)
    }

    /// Same as [`Self::doctor`], with an explicit git checkout for C4 geometry.
    pub fn doctor_with_repo(
        &self,
        org: &str,
        repo: &str,
        day: &str,
        plan_id: &str,
        repo_root: Option<&Path>,
    ) -> ScaffoldResult<ScaffoldDoctorReport> {
        let root = self.plan_root(org, repo, day, plan_id)?;
        let manifest = read_manifest(&root)?;
        validate_identity(&manifest, org, repo, day, plan_id)?;
        let mut report = validate_manifest_plan(&root, &manifest);
        // Path identity (R1) when invoked via store coordinates.
        if let Err(message) = validate_plan_root_identity(&root, &manifest) {
            doctor_error(
                &mut report.errors,
                "identity_mismatch",
                Some("R1"),
                None,
                None,
                &message,
            );
        }
        apply_plan_geometry(&mut report, &root, &manifest, repo_root);
        report.valid = report.errors.is_empty();
        Ok(report)
    }

    /// Doctor a plan by absolute plan root (`…/plans/<plan_id>/`).
    ///
    /// Refuses cleanly when the path is not a directory or has no `manifest.json`
    /// — never panics or stack-traces for non-plan inputs.
    pub fn doctor_plan_root(plan_root: impl AsRef<Path>) -> ScaffoldResult<ScaffoldDoctorReport> {
        doctor_plan_root(plan_root)
    }

    pub fn write_artifact(
        &self,
        org: &str,
        repo: &str,
        day: &str,
        plan_id: &str,
        patch: ScaffoldArtifactPatch,
    ) -> ScaffoldResult<ScaffoldArtifact> {
        let workspace = self.workspace(org, repo, day, Some(plan_id))?;
        if workspace.legacy_read_only {
            return Err(ScaffoldError::ReadOnly {
                message: "legacy scaffold workspaces are read-only".into(),
            });
        }
        let artifact = workspace
            .artifacts
            .iter()
            .find(|artifact| artifact.id == patch.artifact_id)
            .ok_or_else(|| ScaffoldError::ArtifactNotFound {
                id: patch.artifact_id.clone(),
            })?;
        if !artifact.editable {
            return Err(ScaffoldError::ReadOnly {
                message: format!("artifact is not editable: {}", artifact.id),
            });
        }
        let root = PathBuf::from(&workspace.plan_root);
        let path = root.join(validate_relative_markdown_path(&artifact.relative_path)?);
        let refreshed = with_plan_write_lock(&root, || {
            reject_symlink_path(&root, &path)?;
            let actual = content_hash(&fs::read(&path)?);
            if patch.expected_hash != actual {
                return Err(ScaffoldError::Conflict {
                    expected: patch.expected_hash,
                    actual,
                });
            }
            write_atomic(&path, patch.content.as_bytes())?;
            let refreshed = self
                .workspace(org, repo, day, Some(plan_id))?
                .artifacts
                .into_iter()
                .find(|candidate| candidate.id == artifact.id)
                .ok_or_else(|| ScaffoldError::ArtifactNotFound {
                    id: artifact.id.clone(),
                })?;
            append_change(
                &root,
                ScaffoldChange {
                    ts: now_ts(),
                    plan_id: plan_id.to_string(),
                    artifact_id: refreshed.id.clone(),
                    relative_path: refreshed.relative_path.clone(),
                    role: refreshed.role,
                    action: "edit".into(),
                    bytes: refreshed.bytes,
                    checkpointed: refreshed.checkpoint.approved,
                    note: String::new(),
                },
            )?;
            Ok(refreshed)
        })?;
        emit_scaffold_control_event(
            &self.home,
            "scaffold.artifact.saved",
            plan_id,
            &format!("Scaffold artifact {} saved", refreshed.id),
            serde_json::json!({
                "org": org,
                "repo": repo,
                "day": day,
                "plan_id": plan_id,
                "artifact_id": refreshed.id,
                "role": refreshed.role.as_str(),
                "relative_path": refreshed.relative_path,
                "bytes": refreshed.bytes,
            }),
        );
        Ok(refreshed)
    }

    pub fn checkpoint(
        &self,
        org: &str,
        repo: &str,
        day: &str,
        plan_id: &str,
        patch: ScaffoldCheckpointPatch,
    ) -> ScaffoldResult<ScaffoldCheckpoint> {
        let workspace = self.workspace(org, repo, day, Some(plan_id))?;
        let artifact = workspace
            .artifacts
            .iter()
            .find(|artifact| artifact.id == patch.artifact_id)
            .ok_or_else(|| ScaffoldError::ArtifactNotFound {
                id: patch.artifact_id.clone(),
            })?;
        if workspace.legacy_read_only {
            return Err(ScaffoldError::ReadOnly {
                message: "legacy scaffold workspaces are read-only".into(),
            });
        }
        let root = PathBuf::from(&workspace.plan_root);
        let checkpoint = with_plan_write_lock(&root, || {
            let mut store = read_checkpoints(&checkpoint_path(&root));
            let checkpoint = ScaffoldCheckpoint {
                artifact_id: artifact.id.clone(),
                approved: patch.approved,
                note: patch.note,
                updated_at: now_ts(),
            };
            store
                .artifacts
                .insert(checkpoint.artifact_id.clone(), checkpoint.clone());
            write_checkpoints(&checkpoint_path(&root), &store)?;
            append_change(
                &root,
                ScaffoldChange {
                    ts: checkpoint.updated_at.clone(),
                    plan_id: plan_id.to_string(),
                    artifact_id: artifact.id.clone(),
                    relative_path: artifact.relative_path.clone(),
                    role: artifact.role,
                    action: "checkpoint".into(),
                    bytes: artifact.bytes,
                    checkpointed: checkpoint.approved,
                    note: checkpoint.note.clone(),
                },
            )?;
            Ok(checkpoint)
        })?;
        emit_scaffold_control_event(
            &self.home,
            "scaffold.checkpoint.saved",
            plan_id,
            &format!(
                "Scaffold artifact {} checkpointed (approved: {})",
                artifact.id, checkpoint.approved
            ),
            serde_json::json!({
                "org": org,
                "repo": repo,
                "day": day,
                "plan_id": plan_id,
                "artifact_id": artifact.id,
                "role": artifact.role.as_str(),
                "approved": checkpoint.approved,
                "note": checkpoint.note,
            }),
        );
        Ok(checkpoint)
    }

    pub fn write_status(
        &self,
        org: &str,
        repo: &str,
        day: &str,
        plan_id: &str,
        patch: ScaffoldStatusPatch,
    ) -> ScaffoldResult<ScaffoldArtifact> {
        let workspace = self.workspace(org, repo, day, Some(plan_id))?;
        if workspace.legacy_read_only {
            return Err(ScaffoldError::ReadOnly {
                message: "legacy scaffold workspaces are read-only".into(),
            });
        }
        let artifact = workspace
            .artifacts
            .iter()
            .find(|artifact| artifact.id == patch.artifact_id)
            .ok_or_else(|| ScaffoldError::ArtifactNotFound {
                id: patch.artifact_id.clone(),
            })?;
        if !artifact.editable {
            return Err(ScaffoldError::ReadOnly {
                message: format!("artifact is not editable: {}", artifact.id),
            });
        }

        let root = PathBuf::from(&workspace.plan_root);
        let path = root.join(validate_relative_markdown_path(&artifact.relative_path)?);
        let refreshed = with_plan_write_lock(&root, || {
            reject_symlink_path(&root, &path)?;

            let current_bytes = fs::read(&path)?;
            let actual = content_hash(&current_bytes);
            if patch.expected_hash != actual {
                return Err(ScaffoldError::Conflict {
                    expected: patch.expected_hash,
                    actual,
                });
            }
            let current_content = String::from_utf8(current_bytes)
                .map_err(|error| std::io::Error::new(std::io::ErrorKind::InvalidData, error))?;
            let updated_content = update_markdown_status(
                &current_content,
                patch.item_id.as_deref(),
                patch.item_index,
                &patch.status,
            );

            write_atomic(&path, updated_content.as_bytes())?;

            let refreshed = self
                .workspace(org, repo, day, Some(plan_id))?
                .artifacts
                .into_iter()
                .find(|candidate| candidate.id == artifact.id)
                .ok_or_else(|| ScaffoldError::ArtifactNotFound {
                    id: artifact.id.clone(),
                })?;

            let note = patch.note.clone().unwrap_or_default();
            let change_note = if let Some(item) = &patch.item_id {
                format!("item: {item}, status: {}, note: {note}", patch.status)
            } else {
                format!("status: {}, note: {note}", patch.status)
            };

            append_change(
                &root,
                ScaffoldChange {
                    ts: now_ts(),
                    plan_id: plan_id.to_string(),
                    artifact_id: refreshed.id.clone(),
                    relative_path: refreshed.relative_path.clone(),
                    role: refreshed.role,
                    action: "status".into(),
                    bytes: refreshed.bytes,
                    checkpointed: refreshed.checkpoint.approved,
                    note: change_note,
                },
            )?;
            Ok(refreshed)
        })?;
        emit_scaffold_control_event(
            &self.home,
            "scaffold.status.updated",
            plan_id,
            &format!(
                "Scaffold artifact {} status updated to {}",
                refreshed.id, patch.status
            ),
            serde_json::json!({
                "org": org,
                "repo": repo,
                "day": day,
                "plan_id": plan_id,
                "artifact_id": refreshed.id,
                "item_id": patch.item_id,
                "item_index": patch.item_index,
                "status": patch.status,
                "note": patch.note,
                "relative_path": refreshed.relative_path,
                "role": refreshed.role.as_str(),
            }),
        );

        Ok(refreshed)
    }

    pub fn changes(
        &self,
        org: &str,
        repo: &str,
        day: &str,
        plan_id: &str,
    ) -> ScaffoldResult<Vec<ScaffoldChange>> {
        let root = self.plan_root(org, repo, day, plan_id)?;
        let Ok(text) = fs::read_to_string(changes_path(&root)) else {
            return Ok(Vec::new());
        };
        Ok(text
            .lines()
            .filter_map(|line| serde_json::from_str(line).ok())
            .collect())
    }
}

fn workspace_fatal_error(error: &ScaffoldDoctorError) -> bool {
    matches!(
        error.code.as_str(),
        "duplicate_artifact_id"
            | "duplicate_artifact_path"
            | "missing_required_artifact"
            | "missing_manifest_artifact"
            | "path_escape"
            | "writable_symlink"
    )
}

fn read_manifest(root: &Path) -> ScaffoldResult<ScaffoldManifest> {
    Ok(serde_json::from_slice(&fs::read(
        root.join("manifest.json"),
    )?)?)
}

/// Free-function entry used by the `scaffold-doctor` binary and server.
pub fn doctor_plan_root(plan_root: impl AsRef<Path>) -> ScaffoldResult<ScaffoldDoctorReport> {
    doctor_plan_root_in_repo(plan_root, None::<&Path>)
}

/// Doctor a plan against an explicit git checkout (C4 geometry).
///
/// `repo_root = None` discovers the checkout from mission/DRIVER, then cwd.
/// An explicit path that is not a git work tree is fail-closed (no cwd fallback).
pub fn doctor_plan_root_in_repo(
    plan_root: impl AsRef<Path>,
    repo_root: Option<impl AsRef<Path>>,
) -> ScaffoldResult<ScaffoldDoctorReport> {
    let root = plan_root.as_ref();
    if !root.is_dir() {
        return Err(ScaffoldError::InvalidManifest {
            message: format!(
                "refusing: not a plan directory (path does not exist or is not a directory): {}",
                root.display()
            ),
        });
    }
    if !root.join("manifest.json").is_file() {
        return Err(ScaffoldError::InvalidManifest {
            message: format!(
                "refusing: no manifest.json under {} — not a scaffold plan root",
                root.display()
            ),
        });
    }
    let manifest = read_manifest(root)?;
    let mut report = validate_manifest_plan(root, &manifest);
    if let Err(message) = validate_plan_root_identity(root, &manifest) {
        doctor_error(
            &mut report.errors,
            "identity_mismatch",
            Some("R1"),
            None,
            None,
            &message,
        );
    }
    apply_plan_geometry(
        &mut report,
        root,
        &manifest,
        repo_root.as_ref().map(AsRef::as_ref),
    );
    crate::scaffold_verifiers::execute_brief_verifiers_in_repo(
        root,
        &manifest,
        repo_root.as_ref().map(AsRef::as_ref),
        &mut report.errors,
    );
    report.valid = report.errors.is_empty();
    Ok(report)
}

/// C4 geometry: named git baseline must be an ancestor of HEAD, and every
/// repo path named in mission/DRIVER/brief Files must exist on HEAD — unless
/// the Files line marks the path as new with a suffix `(new)` / `(nowy)`,
/// in which case the parent directory must exist on HEAD instead.
///
/// Local `git merge-base --is-ancestor` / `git cat-file` only — no network.
/// C5 may call this after its own verifier inventory.
pub fn apply_plan_geometry(
    report: &mut ScaffoldDoctorReport,
    plan_root: &Path,
    manifest: &ScaffoldManifest,
    repo_root: Option<&Path>,
) {
    let sources = geometry_source_texts(plan_root, manifest);
    let baselines = collect_named_baseline_shas(&sources);
    let named_paths = collect_named_repo_paths(&sources);
    if baselines.is_empty() && named_paths.is_empty() {
        return;
    }

    let resolved = resolve_geometry_repo(plan_root, &sources, repo_root);
    let Some(repo) = resolved else {
        if !baselines.is_empty() {
            doctor_error(
                &mut report.errors,
                "baseline_repo_unresolved",
                Some("C4"),
                None,
                None,
                &format!(
                    "mission/DRIVER names baseline SHA(s) {} but no git checkout was found (pass --repo)",
                    baselines.join(", ")
                ),
            );
        }
        if !named_paths.is_empty() {
            doctor_error(
                &mut report.errors,
                "named_path_repo_unresolved",
                Some("C4"),
                None,
                None,
                &format!(
                    "plan/briefs name repo path(s) {} but no git checkout was found (pass --repo)",
                    named_paths
                        .iter()
                        .map(|named| named.rel.as_str())
                        .take(6)
                        .collect::<Vec<_>>()
                        .join(", ")
                ),
            );
        }
        return;
    };

    for sha in &baselines {
        match git_is_ancestor_of_head(&repo, sha) {
            Ok(true) => {}
            Ok(false) => doctor_error(
                &mut report.errors,
                "baseline_not_ancestor",
                Some("C4"),
                None,
                None,
                &format!(
                    "named baseline {sha} is not an ancestor of HEAD (`git merge-base --is-ancestor`)"
                ),
            ),
            Err(message) => doctor_error(
                &mut report.errors,
                "baseline_unknown",
                Some("C4"),
                None,
                None,
                &message,
            ),
        }
    }

    for named in &named_paths {
        let rel = named.rel.as_str();
        if named.is_new {
            let parent = parent_repo_path(rel);
            if !git_tree_exists_on_head(&repo, parent) {
                let parent_label = if parent.is_empty() { "." } else { parent };
                doctor_error(
                    &mut report.errors,
                    "named_path_parent_missing",
                    Some("C4"),
                    None,
                    Some(rel),
                    &format!(
                        "named path `{rel}` is marked (new) but parent directory `{parent_label}` is missing on HEAD"
                    ),
                );
            }
        } else if !git_path_exists_on_head(&repo, rel) {
            doctor_error(
                &mut report.errors,
                "named_path_missing",
                Some("C4"),
                None,
                Some(rel),
                &format!("named path `{rel}` is missing on HEAD"),
            );
        }
    }
}

/// Collect delivery-verifier command lines from briefs. C5 executes them.
#[must_use]
pub fn collect_delivery_verifiers(
    plan_root: impl AsRef<Path>,
    manifest: &ScaffoldManifest,
) -> Vec<ScaffoldVerifierProbe> {
    let root = plan_root.as_ref();
    let mut probes = Vec::new();
    for artifact in &manifest.artifacts {
        if artifact.role != ScaffoldArtifactRole::Brief {
            continue;
        }
        let Ok(path) = declared_path(root, artifact) else {
            continue;
        };
        let Ok(content) = fs::read_to_string(&path) else {
            continue;
        };
        let Some(gates) = section_body(&content, "gates") else {
            continue;
        };
        for line in gates.lines() {
            let trimmed = line.trim();
            if trimmed.is_empty() || trimmed.starts_with('#') || trimmed.starts_with("```") {
                continue;
            }
            if has_verifier_command(trimmed) {
                let command = trimmed.trim_start_matches('$').trim().to_string();
                probes.push(ScaffoldVerifierProbe {
                    artifact_id: artifact.id.clone(),
                    path: artifact.path.clone(),
                    command,
                });
            }
        }
    }
    probes
}

struct GeometrySources {
    mission_driver: Vec<(String, String)>,
    briefs: Vec<(String, String)>,
}

fn geometry_source_texts(plan_root: &Path, manifest: &ScaffoldManifest) -> GeometrySources {
    let mut mission_driver = Vec::new();
    let mut briefs = Vec::new();
    for artifact in &manifest.artifacts {
        let Ok(path) = declared_path(plan_root, artifact) else {
            continue;
        };
        let Ok(content) = fs::read_to_string(&path) else {
            continue;
        };
        if is_mission_or_driver(artifact, &content) {
            mission_driver.push((artifact.id.clone(), content));
        } else if artifact.role == ScaffoldArtifactRole::Brief {
            briefs.push((artifact.id.clone(), content));
        }
    }
    GeometrySources {
        mission_driver,
        briefs,
    }
}

fn is_mission_or_driver(artifact: &ScaffoldArtifactDeclaration, content: &str) -> bool {
    if artifact.role == ScaffoldArtifactRole::Driver {
        return true;
    }
    if artifact.id.eq_ignore_ascii_case("mission") {
        return true;
    }
    let file = artifact
        .path
        .rsplit('/')
        .next()
        .unwrap_or(artifact.path.as_str());
    if file.eq_ignore_ascii_case("mission.md") {
        return true;
    }
    parse_frontmatter(content).is_some_and(|frontmatter| {
        frontmatter
            .get("role")
            .is_some_and(|role| role.eq_ignore_ascii_case("mission"))
    })
}

fn collect_named_baseline_shas(sources: &GeometrySources) -> Vec<String> {
    let mut shas = BTreeSet::new();
    for (_, content) in &sources.mission_driver {
        extract_named_baseline_shas(content, &mut shas);
    }
    shas.into_iter().collect()
}

struct NamedRepoPath {
    rel: String,
    is_new: bool,
}

fn collect_named_repo_paths(sources: &GeometrySources) -> Vec<NamedRepoPath> {
    let mut paths = BTreeMap::new();
    for (_, content) in &sources.mission_driver {
        extract_repo_paths_from_text(content, false, &mut paths);
    }
    for (_, content) in &sources.briefs {
        if let Some(files) = section_body(content, "files") {
            extract_repo_paths_from_text(&files, true, &mut paths);
        }
    }
    paths
        .into_iter()
        .map(|(rel, is_new)| NamedRepoPath { rel, is_new })
        .collect()
}

fn record_named_path(paths: &mut BTreeMap<String, bool>, path: String, is_new: bool) {
    paths
        .entry(path)
        .and_modify(|was_new| *was_new &= is_new)
        .or_insert(is_new);
}

const BASELINE_MARKERS: &[&str] = &[
    "authoring baseline",
    "original baseline",
    "reference baseline",
    "operator_chosen_baseline",
    "orientation head",
    "handoff baseline",
    "parent_branch",
    "baseline_branch",
    "baseline_sha",
    "git baseline",
    "scaffold baseline",
];

fn extract_named_baseline_shas(content: &str, shas: &mut BTreeSet<String>) {
    if let Some(frontmatter) = parse_frontmatter(content) {
        for key in [
            "baseline_sha",
            "baseline",
            "parent_branch",
            "baseline_branch",
            "git_baseline",
        ] {
            if let Some(value) = frontmatter.get(key) {
                collect_git_shas(value, shas);
            }
        }
    }
    for line in content.lines() {
        collect_baseline_shas_from_line(line, shas);
    }
}

fn collect_baseline_shas_from_line(line: &str, shas: &mut BTreeSet<String>) {
    let lower = line.to_ascii_lowercase();
    let mut starts = Vec::new();
    for marker in BASELINE_MARKERS {
        let mut offset = 0usize;
        while let Some(idx) = lower[offset..].find(marker) {
            starts.push(offset + idx + marker.len());
            offset += idx + marker.len();
        }
    }
    if starts.is_empty()
        && let Some(idx) = word_index(&lower, "baseline")
    {
        starts.push(idx + "baseline".len());
    }
    for start in starts {
        if start <= line.len() {
            collect_git_shas(&line[start..], shas);
        }
    }
}

fn word_index(haystack: &str, word: &str) -> Option<usize> {
    let mut offset = 0usize;
    for token in haystack.split_inclusive(|c: char| !c.is_ascii_alphanumeric() && c != '_') {
        let trimmed = token.trim_end_matches(|c: char| !c.is_ascii_alphanumeric() && c != '_');
        if trimmed == word {
            return Some(offset);
        }
        offset += token.len();
    }
    None
}

fn collect_git_shas(text: &str, shas: &mut BTreeSet<String>) {
    let bytes = text.as_bytes();
    let mut index = 0usize;
    while index < bytes.len() {
        if bytes[index].is_ascii_hexdigit() {
            let start = index;
            while index < bytes.len() && bytes[index].is_ascii_hexdigit() {
                index += 1;
            }
            let token = &text[start..index];
            if is_git_sha(token) && !preceded_by_sha256(&text[..start]) {
                shas.insert(token.to_ascii_lowercase());
            }
        } else {
            index += 1;
        }
    }
}

fn preceded_by_sha256(prefix: &str) -> bool {
    let trimmed = prefix.trim_end_matches(|c: char| c == ':' || c.is_ascii_whitespace());
    trimmed
        .len()
        .checked_sub(6)
        .is_some_and(|start| trimmed[start..].eq_ignore_ascii_case("sha256"))
}

fn is_git_sha(token: &str) -> bool {
    let len = token.len();
    (7..=40).contains(&len)
        && token.bytes().all(|byte| byte.is_ascii_hexdigit())
        && token.bytes().any(|byte| byte.is_ascii_digit())
}

fn extract_repo_paths_from_text(
    text: &str,
    files_section: bool,
    paths: &mut BTreeMap<String, bool>,
) {
    for line in text.lines() {
        if is_plan_store_line(line) {
            continue;
        }
        for span in backtick_spans(line) {
            if let Some(path) = normalize_named_path(&span) {
                let is_new = files_section && path_marked_new(line, &span);
                if files_section && !is_new && path_marked_create_only(line, &span) {
                    continue;
                }
                record_named_path(paths, path, is_new);
            }
        }
        if files_section {
            let trimmed = line.trim_start();
            let item = trimmed
                .strip_prefix('-')
                .or_else(|| trimmed.strip_prefix('*'))
                .map(str::trim);
            if let Some(item) = item {
                let token = item
                    .trim_start_matches(['[', ']', 'x', 'X', '~', '?', '!', ' '])
                    .split_whitespace()
                    .next()
                    .unwrap_or("");
                if let Some(path) = normalize_named_path(token) {
                    let is_new = path_marked_new(line, token);
                    if !is_new && path_marked_create_only(line, token) {
                        continue;
                    }
                    record_named_path(paths, path, is_new);
                }
            }
        }
    }
}

fn is_plan_store_line(line: &str) -> bool {
    line.contains("/.vibecrafted/") || line.contains("/artifacts/") && line.contains("/plans/")
}

fn backtick_spans(text: &str) -> Vec<String> {
    let mut spans = Vec::new();
    let mut rest = text;
    while let Some(start) = rest.find('`') {
        rest = &rest[start + 1..];
        let Some(end) = rest.find('`') else {
            break;
        };
        let inner = rest[..end].trim();
        if !inner.is_empty() && !inner.contains('\n') {
            spans.push(inner.to_string());
        }
        rest = &rest[end + 1..];
    }
    spans
}

fn path_marked_new(line: &str, path: &str) -> bool {
    let Some(index) = line.find(path) else {
        return false;
    };
    let rest = line[index + path.len()..]
        .trim_start_matches('`')
        .trim_start()
        .to_ascii_lowercase();
    rest.starts_with("(new)") || rest.starts_with("(nowy)")
}

fn parent_repo_path(rel: &str) -> &str {
    match rel.rsplit_once('/') {
        Some((parent, _)) if !parent.is_empty() => parent,
        _ => "",
    }
}

fn path_marked_create_only(line: &str, path: &str) -> bool {
    let Some(index) = line.find(path) else {
        return false;
    };
    let before = line[..index].to_ascii_lowercase();
    let window = if before.len() > 56 {
        &before[before.len() - 56..]
    } else {
        before.as_str()
    };
    let create = window.contains("create")
        || window.contains("new file")
        || window.contains("or new")
        || window.contains("(new ");
    let existing = window.contains("edit")
        || window.contains("read")
        || window.contains("do not")
        || window.contains("touch");
    create && !existing
}

fn normalize_named_path(raw: &str) -> Option<String> {
    let trimmed = raw
        .trim()
        .trim_matches(|c: char| matches!(c, ',' | ';' | '.' | ':' | ')' | '(' | '"' | '\''));
    if trimmed.is_empty() || trimmed.starts_with("~/") || trimmed.starts_with('$') {
        return None;
    }
    if trimmed.contains("://") || trimmed.contains(' ') {
        return None;
    }
    if trimmed.contains('*')
        || trimmed.contains('?')
        || trimmed.contains('{')
        || trimmed.contains('}')
    {
        return None;
    }
    if trimmed.contains("..") {
        return None;
    }
    let relative = if trimmed.starts_with('/') {
        return None;
    } else {
        trimmed.trim_start_matches("./")
    };
    if !looks_like_repo_path(relative) {
        return None;
    }
    Some(relative.to_string())
}

fn looks_like_repo_path(path: &str) -> bool {
    if !path.contains('/') || path.starts_with('/') {
        return false;
    }
    let first = path.split('/').next().unwrap_or("");
    if matches!(first, "origin" | "remotes" | "refs" | "heads") {
        return false;
    }
    if path
        .split('/')
        .any(|part| part.is_empty() || part == "." || part == "..")
    {
        return false;
    }
    Path::new(path).extension().is_some_and(|extension| {
        let ext = extension.to_string_lossy();
        !ext.is_empty() && ext.chars().all(|c| c.is_ascii_alphanumeric())
    })
}

fn resolve_geometry_repo(
    _plan_root: &Path,
    sources: &GeometrySources,
    explicit: Option<&Path>,
) -> Option<PathBuf> {
    if let Some(explicit) = explicit {
        return git_toplevel(explicit);
    }
    for (_, content) in &sources.mission_driver {
        if let Some(declared) = parse_declared_repo_root(content)
            && let Some(top) = git_toplevel(&declared)
        {
            return Some(top);
        }
        for absolute in extract_absolute_fs_paths(content) {
            if absolute.contains("/.vibecrafted/") {
                continue;
            }
            let candidate = PathBuf::from(&absolute);
            let start = if candidate.is_file() {
                candidate.parent().map(Path::to_path_buf)
            } else {
                Some(candidate)
            };
            if let Some(start) = start
                && let Some(top) = git_toplevel(&start)
            {
                return Some(top);
            }
        }
    }
    std::env::current_dir()
        .ok()
        .and_then(|cwd| git_toplevel(&cwd))
}

fn parse_declared_repo_root(content: &str) -> Option<PathBuf> {
    for line in content.lines() {
        let trimmed = line.trim().trim_start_matches(['-', '*']).trim();
        let lower = trimmed.to_ascii_lowercase();
        const KEYS: &[&str] = &[
            "baseline_repo_root:",
            "repository root:",
            "repo target:",
            "repo:",
        ];
        let Some(key) = KEYS.iter().copied().find(|key| lower.starts_with(*key)) else {
            continue;
        };
        let value = trimmed.get(key.len()..).unwrap_or("").trim();
        let cleaned = value
            .trim_matches('`')
            .split_whitespace()
            .next()
            .unwrap_or("")
            .trim_matches(|c: char| matches!(c, ',' | ';' | '.' | '"' | '\''));
        if cleaned.starts_with('/') {
            return Some(PathBuf::from(cleaned));
        }
    }
    None
}

fn extract_absolute_fs_paths(content: &str) -> Vec<String> {
    let mut paths = Vec::new();
    for line in content.lines() {
        let mut rest = line;
        while let Some(idx) = rest.find('/') {
            if idx > 0 {
                let prev = rest.as_bytes()[idx - 1];
                if prev != b' ' && prev != b'`' && prev != b'"' && prev != b'\'' && prev != b'(' {
                    rest = &rest[idx + 1..];
                    continue;
                }
            }
            let slice = &rest[idx..];
            let end = slice
                .find(|c: char| {
                    c.is_whitespace() || matches!(c, '`' | '"' | '\'' | ')' | ']' | ',')
                })
                .unwrap_or(slice.len());
            let path = &slice[..end];
            if path.starts_with("/Users/")
                || path.starts_with("/home/")
                || path.starts_with("/Volumes/")
            {
                paths.push(path.to_string());
            }
            rest = &slice[end.max(1)..];
        }
    }
    paths
}

fn git_toplevel(path: &Path) -> Option<PathBuf> {
    if !path.exists() {
        return None;
    }
    let start = if path.is_file() { path.parent()? } else { path };
    let output = git_command(start, &["rev-parse", "--show-toplevel"])?;
    if !output.status.success() {
        return None;
    }
    let top = String::from_utf8_lossy(&output.stdout).trim().to_string();
    if top.is_empty() {
        None
    } else {
        Some(PathBuf::from(top))
    }
}

fn git_is_ancestor_of_head(repo: &Path, sha: &str) -> Result<bool, String> {
    let object = format!("{sha}^{{commit}}");
    let exists = git_command(repo, &["cat-file", "-e", &object])
        .ok_or_else(|| format!("git cat-file failed while resolving baseline {sha}"))?;
    if !exists.status.success() {
        return Err(format!(
            "named baseline {sha} is not a commit in this repository"
        ));
    }
    let output = git_command(repo, &["merge-base", "--is-ancestor", sha, "HEAD"])
        .ok_or_else(|| format!("git merge-base failed while checking baseline {sha}"))?;
    match output.status.code() {
        Some(0) => Ok(true),
        Some(1) => Ok(false),
        _ => Err(format!(
            "git merge-base --is-ancestor {sha} HEAD failed: {}",
            String::from_utf8_lossy(&output.stderr).trim()
        )),
    }
}

fn git_path_exists_on_head(repo: &Path, relative: &str) -> bool {
    if relative.starts_with('-') {
        return false;
    }
    let spec = format!("HEAD:{relative}");
    git_command(repo, &["cat-file", "-e", &spec]).is_some_and(|output| output.status.success())
}

fn git_tree_exists_on_head(repo: &Path, relative: &str) -> bool {
    if relative.is_empty() {
        return true;
    }
    if relative.starts_with('-') {
        return false;
    }
    let spec = format!("HEAD:{relative}");
    git_command(repo, &["cat-file", "-t", &spec]).is_some_and(|output| {
        output.status.success() && String::from_utf8_lossy(&output.stdout).trim() == "tree"
    })
}

fn git_command(repo: &Path, args: &[&str]) -> Option<std::process::Output> {
    Command::new("git")
        .current_dir(repo)
        .args(args)
        .env_remove("GIT_DIR")
        .env_remove("GIT_WORK_TREE")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .output()
        .ok()
}

fn validate_identity(
    manifest: &ScaffoldManifest,
    org: &str,
    repo: &str,
    day: &str,
    plan_id: &str,
) -> ScaffoldResult<()> {
    if manifest.schema_version != SCAFFOLD_SCHEMA_VERSION
        || manifest.org != org
        || manifest.repo != repo
        || manifest.day != day
        || manifest.plan_id != plan_id
    {
        return Err(ScaffoldError::InvalidManifest {
            message: "manifest identity does not match its canonical plan path".into(),
        });
    }
    Ok(())
}

/// R1 — plan root must be `…/artifacts/<org>/<repo>/<day>/plans/<plan_id>` matching the manifest.
fn validate_plan_root_identity(root: &Path, manifest: &ScaffoldManifest) -> Result<(), String> {
    let canonical = root.canonicalize().unwrap_or_else(|_| root.to_path_buf());
    let components: Vec<String> = canonical
        .components()
        .filter_map(|component| match component {
            Component::Normal(value) => Some(value.to_string_lossy().into_owned()),
            _ => None,
        })
        .collect();
    let expected = [
        "artifacts",
        manifest.org.as_str(),
        manifest.repo.as_str(),
        manifest.day.as_str(),
        "plans",
        manifest.plan_id.as_str(),
    ];
    let tail_ok = components
        .windows(expected.len())
        .any(|window| window.iter().map(String::as_str).eq(expected));
    if !tail_ok {
        return Err(format!(
            "plan root identity mismatch: path {} must end with artifacts/{}/{}/{}/plans/{}",
            root.display(),
            manifest.org,
            manifest.repo,
            manifest.day,
            manifest.plan_id
        ));
    }
    if manifest.schema_version != SCAFFOLD_SCHEMA_VERSION {
        return Err(format!(
            "unsupported schema_version {:?} (expected {SCAFFOLD_SCHEMA_VERSION})",
            manifest.schema_version
        ));
    }
    Ok(())
}

fn validate_manifest_plan(root: &Path, manifest: &ScaffoldManifest) -> ScaffoldDoctorReport {
    let mut errors = Vec::new();
    let mut ids = BTreeSet::new();
    let mut paths = BTreeSet::new();
    let declared_ids: BTreeSet<&str> = manifest
        .artifacts
        .iter()
        .map(|artifact| artifact.id.as_str())
        .collect();
    let mut role_counts = BTreeMap::new();
    let mut needs_design_cuts = Vec::new();
    let mut design_doc_count = 0usize;

    for artifact in &manifest.artifacts {
        if !ids.insert(artifact.id.clone()) {
            doctor_error(
                &mut errors,
                "duplicate_artifact_id",
                Some("R3"),
                Some(&artifact.id),
                Some(&artifact.path),
                "duplicate artifact id",
            );
        }
        if !paths.insert(artifact.path.clone()) {
            doctor_error(
                &mut errors,
                "duplicate_artifact_path",
                Some("R3"),
                Some(&artifact.id),
                Some(&artifact.path),
                "duplicate artifact path",
            );
        }
        *role_counts.entry(artifact.role.as_str()).or_insert(0usize) += 1;
        if artifact.role == ScaffoldArtifactRole::DesignDoc {
            design_doc_count += 1;
        }
        for dependency in &artifact.dependencies {
            if !declared_ids.contains(dependency.as_str()) {
                doctor_error(
                    &mut errors,
                    "unknown_dependency",
                    Some("R3"),
                    Some(&artifact.id),
                    Some(&artifact.path),
                    &format!("unknown dependency: {dependency}"),
                );
            }
        }
        match declared_path(root, artifact) {
            Ok(path) => {
                if !path.is_file() {
                    let code = if artifact.required {
                        "missing_required_artifact"
                    } else {
                        "missing_manifest_artifact"
                    };
                    doctor_error(
                        &mut errors,
                        code,
                        Some("R2"),
                        Some(&artifact.id),
                        Some(&artifact.path),
                        "manifest artifact is missing from disk",
                    );
                } else {
                    if artifact.editable && path_has_symlink(root, &path) {
                        doctor_error(
                            &mut errors,
                            "writable_symlink",
                            Some("R4"),
                            Some(&artifact.id),
                            Some(&artifact.path),
                            "editable artifact path contains a symlink",
                        );
                    }
                    if fs::metadata(&path).is_ok_and(|metadata| metadata.len() == 0) {
                        doctor_error(
                            &mut errors,
                            "empty_contract",
                            Some("R2"),
                            Some(&artifact.id),
                            Some(&artifact.path),
                            "declared artifact is empty",
                        );
                    }
                    if let Ok(content) = fs::read_to_string(&path) {
                        if artifact.role != ScaffoldArtifactRole::Dispatch {
                            validate_frontmatter(artifact, &content, &mut errors);
                        }
                        validate_role_contract(artifact, &content, &mut errors);
                        if artifact.role == ScaffoldArtifactRole::Driver {
                            validate_reception_matrix(root, artifact, &content, &mut errors);
                        }
                        if artifact.role == ScaffoldArtifactRole::Brief {
                            validate_brief_naming(artifact, &mut errors);
                            validate_brief_sections(artifact, &content, &mut errors);
                            validate_acceptance_contract(artifact, &content, &mut errors);
                            if brief_needs_design(&content) {
                                needs_design_cuts.push(artifact.id.clone());
                            }
                        }
                    }
                }
            }
            Err(error) => doctor_error(
                &mut errors,
                "path_escape",
                Some("R4"),
                Some(&artifact.id),
                Some(&artifact.path),
                &error.to_string(),
            ),
        }
    }

    // R9 — exactly one DRIVER
    if role_counts.get("driver").copied() != Some(1) {
        doctor_error(
            &mut errors,
            "driver_contract",
            Some("R9"),
            None,
            None,
            "manifest must declare exactly one driver",
        );
    }
    // R6 — exactly one wave-atlas
    if role_counts.get("wave-atlas").copied() != Some(1) {
        doctor_error(
            &mut errors,
            "atlas_contract",
            Some("R6"),
            None,
            None,
            "manifest must declare exactly one wave-atlas",
        );
    }

    // R5 — briefs on disk ↔ manifest
    let mut briefs_on_disk = Vec::new();
    collect_markdown(&root.join("briefs"), &mut briefs_on_disk);
    for path in briefs_on_disk {
        if let Ok(relative) = relative_string(root, &path)
            && !paths.contains(&relative)
        {
            doctor_error(
                &mut errors,
                "brief_absent_from_manifest",
                Some("R5"),
                None,
                Some(&relative),
                &format!("brief on disk is not declared in manifest: {relative}"),
            );
        }
    }

    // R10 — design docs for needs_design cuts
    if !needs_design_cuts.is_empty() && design_doc_count == 0 {
        doctor_error(
            &mut errors,
            "design_doc_missing",
            Some("R10"),
            None,
            None,
            &format!(
                "cuts marked needs_design require a design-doc artifact; flagged: {}",
                needs_design_cuts.join(", ")
            ),
        );
    }

    ScaffoldDoctorReport {
        valid: errors.is_empty(),
        plan_id: manifest.plan_id.clone(),
        plan_root: root.display().to_string(),
        artifact_ids: manifest
            .artifacts
            .iter()
            .map(|artifact| artifact.id.clone())
            .collect(),
        errors,
    }
}

fn doctor_error(
    errors: &mut Vec<ScaffoldDoctorError>,
    code: &str,
    rule: Option<&str>,
    artifact_id: Option<&str>,
    path: Option<&str>,
    message: &str,
) {
    errors.push(ScaffoldDoctorError {
        code: code.into(),
        rule: rule.map(str::to_string),
        artifact_id: artifact_id.map(str::to_string),
        path: path.map(str::to_string),
        message: message.into(),
    });
}

fn parse_frontmatter(content: &str) -> Option<BTreeMap<String, String>> {
    if !content.starts_with("---\n") && !content.starts_with("---\r\n") {
        return None;
    }
    let rest = content
        .strip_prefix("---\r\n")
        .or_else(|| content.strip_prefix("---\n"))?;
    let body = rest
        .split_once("\n---")
        .map(|(front, _)| front)
        .unwrap_or(rest);
    let mut map = BTreeMap::new();
    for line in body.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        if let Some((key, value)) = trimmed.split_once(':') {
            map.insert(key.trim().to_string(), value.trim().to_string());
        }
    }
    Some(map)
}

/// R11 — every markdown artifact must open with YAML frontmatter carrying the
/// six required keys. Mixed packages (some with, some without) refuse.
fn validate_frontmatter(
    artifact: &ScaffoldArtifactDeclaration,
    content: &str,
    errors: &mut Vec<ScaffoldDoctorError>,
) {
    let Some(frontmatter) = parse_frontmatter(content) else {
        doctor_error(
            errors,
            "frontmatter_missing",
            Some("R11"),
            Some(&artifact.id),
            Some(&artifact.path),
            "markdown artifact lacks YAML frontmatter (mixed or bare packages refuse)",
        );
        return;
    };
    let mut missing = Vec::new();
    for key in FRONTMATTER_REQUIRED {
        if frontmatter
            .get(*key)
            .map(|value| value.is_empty())
            .unwrap_or(true)
        {
            missing.push(*key);
        }
    }
    if !missing.is_empty() {
        doctor_error(
            errors,
            "frontmatter_incomplete",
            Some("R11"),
            Some(&artifact.id),
            Some(&artifact.path),
            &format!("frontmatter missing required keys: {}", missing.join(", ")),
        );
    }
    if let Some(role) = frontmatter.get("role") {
        let role = role.trim();
        let role_ok = role == artifact.role.as_str()
            || (artifact.role == ScaffoldArtifactRole::Other && role == "mission");
        if !role_ok {
            doctor_error(
                errors,
                "frontmatter_drift",
                Some("R11"),
                Some(&artifact.id),
                Some(&artifact.path),
                &format!(
                    "frontmatter role `{role}` does not match manifest role `{}`",
                    artifact.role.as_str()
                ),
            );
        }
    }
    for key in ["id", "artifact_id"] {
        if let Some(value) = frontmatter.get(key)
            && value != &artifact.id
        {
            doctor_error(
                errors,
                "frontmatter_drift",
                Some("R11"),
                Some(&artifact.id),
                Some(&artifact.path),
                &format!("frontmatter {key} does not match manifest id"),
            );
        }
    }
}

fn validate_role_contract(
    artifact: &ScaffoldArtifactDeclaration,
    content: &str,
    errors: &mut Vec<ScaffoldDoctorError>,
) {
    match artifact.role {
        ScaffoldArtifactRole::Driver => validate_driver_contract(artifact, content, errors),
        ScaffoldArtifactRole::WaveAtlas => validate_atlas_contract(artifact, content, errors),
        ScaffoldArtifactRole::Tracker => validate_tracker_contract(artifact, content, errors),
        _ => {}
    }
}

/// R9 — DRIVER carries all five: full paths · why-graph · ready commands ·
/// `[ ]→[x]` rule verbatim · status snapshot (dou-index).
fn validate_driver_contract(
    artifact: &ScaffoldArtifactDeclaration,
    content: &str,
    errors: &mut Vec<ScaffoldDoctorError>,
) {
    let lower = content.to_ascii_lowercase();
    let mut missing = Vec::new();
    // 1. Full absolute paths
    let has_abs_path = content.lines().any(|line| {
        let t = line.trim();
        t.contains("/Users/")
            || t.contains("/home/")
            || t.contains("/Volumes/")
            || t.contains("~/.vibecrafted/")
            || t.contains("$HOME/")
            || (t.contains("`/") && t.contains('/'))
    }) || lower.contains("pełne ścieżki")
        || lower.contains("full absolute")
        || lower.contains("absolute path");
    if !has_abs_path {
        missing.push("full absolute paths");
    }
    // 2. Dependency graph WITH why on edges
    let has_graph = lower.contains("why")
        || lower.contains("dlaczego")
        || lower.contains("graf")
        || lower.contains("dependenc");
    if !has_graph {
        missing.push("dependency graph with why");
    }
    // 3. Ready commands
    if !lower.contains("vibecrafted ") {
        missing.push("ready vibecrafted commands");
    }
    // 4. Literal [ ]→[x] rule (unicode arrow preferred; ASCII fallback accepted only with
    // the full alphabet line nearby is still not enough — require the unicode form OR both
    // `[~]→[x]` / `[ ]→[x]` as skill quotes).
    let has_rule = content.contains("[ ]→[x]")
        || content.contains("[~]→[x]")
        || (content.contains("[ ]->[x]") && content.contains("delivery-verifier"));
    if !has_rule {
        missing.push("`[ ]→[x]` rule verbatim");
    }
    // 5. Live status snapshot + dou-index
    if !lower.contains("dou-index") {
        missing.push("status snapshot (dou-index)");
    }
    if !missing.is_empty() {
        doctor_error(
            errors,
            "driver_contract",
            Some("R9"),
            Some(&artifact.id),
            Some(&artifact.path),
            &format!("DRIVER.md missing required parts: {}", missing.join(", ")),
        );
    }
}

/// R12 — DRIVER carries the reception matrix (Odbiór, Founder 2026-09-15):
/// a section whose heading names the odbiór/reception, the three-signature
/// line `Worker [ ] Operator [ ] Founder [ ]`, and a Founder box that is
/// NEVER pre-checked by an agent. `Founder [x]` is valid only when the plan
/// root carries founder acceptance evidence at `acceptance/founder.json`
/// (the surface `vibecrafted accept <plan> --founder` writes). Without that
/// file, a checked Founder box is a forged signature and the plan is refused.
fn validate_reception_matrix(
    plan_root: &Path,
    artifact: &ScaffoldArtifactDeclaration,
    content: &str,
    errors: &mut Vec<ScaffoldDoctorError>,
) {
    let lower = content.to_lowercase();
    let mut missing = Vec::new();
    let has_section = lower.contains("odbi") || lower.contains("reception");
    if !has_section {
        missing.push("an `Odbiór (matryca wyników)` section");
    }
    let has_triple =
        lower.contains("worker [") && lower.contains("operator [") && lower.contains("founder [");
    if !has_triple {
        missing.push("the `Worker [ ] Operator [ ] Founder [ ]` signature line");
    }
    if !missing.is_empty() {
        doctor_error(
            errors,
            "reception_matrix",
            Some("R12"),
            Some(&artifact.id),
            Some(&artifact.path),
            &format!(
                "DRIVER.md missing reception matrix parts: {}",
                missing.join(", ")
            ),
        );
    }
    let mut founder_column = None;
    let mut founder_checked = false;
    for line in lower.lines() {
        let trimmed = line.trim();
        if !trimmed.starts_with('|') || !trimmed.ends_with('|') {
            continue;
        }
        let cells = trimmed
            .trim_matches('|')
            .split('|')
            .map(str::trim)
            .collect::<Vec<_>>();
        if let Some(index) = cells.iter().position(|cell| *cell == "founder") {
            founder_column = Some(index);
        } else if founder_column.is_some_and(|index| cells.get(index) == Some(&"[x]")) {
            founder_checked = true;
            break;
        }
    }
    if founder_checked && !plan_root.join("acceptance/founder.json").is_file() {
        doctor_error(
            errors,
            "reception_matrix",
            Some("R12"),
            Some(&artifact.id),
            Some(&artifact.path),
            "Founder [x] without acceptance/founder.json — an agent never signs for the Founder",
        );
    }
}

/// R6 — atlas has wave atlas + dependency graph.
fn validate_atlas_contract(
    artifact: &ScaffoldArtifactDeclaration,
    content: &str,
    errors: &mut Vec<ScaffoldDoctorError>,
) {
    let lower = content.to_ascii_lowercase();
    let has_wave = lower.contains("wave")
        || lower.contains("fala")
        || lower.contains("| cut |")
        || lower.contains("| **w");
    let has_graph = lower.contains("dependenc")
        || lower.contains("graf")
        || lower.contains("zależy")
        || content.contains("→")
        || content.contains("->");
    let mut missing = Vec::new();
    if !has_wave {
        missing.push("wave atlas table");
    }
    if !has_graph {
        missing.push("dependency graph");
    }
    if !missing.is_empty() {
        doctor_error(
            errors,
            "atlas_contract",
            Some("R6"),
            Some(&artifact.id),
            Some(&artifact.path),
            &format!("wave-atlas missing: {}", missing.join(", ")),
        );
    }
}

fn validate_tracker_contract(
    artifact: &ScaffoldArtifactDeclaration,
    content: &str,
    errors: &mut Vec<ScaffoldDoctorError>,
) {
    let lower = content.to_ascii_lowercase();
    // Tracker needs a state alphabet / checkbox column — "stan" is the PL synonym.
    let has_state = lower.contains("state")
        || lower.contains("stan")
        || content.contains("[ ]")
        || content.contains("[x]");
    if !has_state {
        doctor_error(
            errors,
            "tracker_contract",
            Some("R6"),
            Some(&artifact.id),
            Some(&artifact.path),
            "tracker lacks state markers ([ ] / state / stan column)",
        );
    }
}

/// R7 — briefs/<wave>-<slot>_<slug>.md
fn validate_brief_naming(
    artifact: &ScaffoldArtifactDeclaration,
    errors: &mut Vec<ScaffoldDoctorError>,
) {
    let path = artifact.path.as_str();
    let ok = path.starts_with("briefs/")
        && path.ends_with(".md")
        && path.strip_prefix("briefs/").is_some_and(brief_filename_ok);
    if !ok {
        doctor_error(
            errors,
            "brief_naming",
            Some("R7"),
            Some(&artifact.id),
            Some(&artifact.path),
            "brief path must match briefs/<wave>-<slot>_<slug>.md",
        );
    }
}

fn brief_filename_ok(name: &str) -> bool {
    // <wave>-<slot>_<slug>.md  e.g. W1-01_enclave-root.md or 1-01_foo.md
    let Some(stem) = name.strip_suffix(".md") else {
        return false;
    };
    let Some((left, slug)) = stem.split_once('_') else {
        return false;
    };
    if slug.is_empty()
        || !slug
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
    {
        return false;
    }
    let Some((wave, slot)) = left.split_once('-') else {
        return false;
    };
    if wave.is_empty() || slot.is_empty() {
        return false;
    }
    let wave_ok = wave.chars().all(|c| c.is_ascii_alphanumeric());
    let slot_ok = slot.chars().all(|c| c.is_ascii_digit());
    wave_ok && slot_ok
}

/// R7 — all 12 brief sections present as headings.
fn validate_brief_sections(
    artifact: &ScaffoldArtifactDeclaration,
    content: &str,
    errors: &mut Vec<ScaffoldDoctorError>,
) {
    let headings: Vec<String> = content
        .lines()
        .filter_map(|line| {
            let trimmed = line.trim();
            if trimmed.starts_with('#') {
                Some(trimmed.to_ascii_lowercase())
            } else {
                None
            }
        })
        .collect();
    let mut missing = Vec::new();
    for section in BRIEF_SECTIONS {
        let found = headings.iter().any(|heading| heading.contains(section));
        if !found {
            missing.push(*section);
        }
    }
    if !missing.is_empty() {
        doctor_error(
            errors,
            "brief_sections",
            Some("R7"),
            Some(&artifact.id),
            Some(&artifact.path),
            &format!(
                "brief missing required section headings: {}",
                missing.join(", ")
            ),
        );
    }
}

/// R8 — acceptance bullets are atomic (checkbox state) and verifier-backed
/// (Gates section carries a runnable delivery-verifier, or each bullet names one).
fn validate_acceptance_contract(
    artifact: &ScaffoldArtifactDeclaration,
    content: &str,
    errors: &mut Vec<ScaffoldDoctorError>,
) {
    let acceptance = section_body(content, "acceptance");
    let gates = section_body(content, "gates");
    let Some(acceptance) = acceptance else {
        doctor_error(
            errors,
            "acceptance_contract",
            Some("R8"),
            Some(&artifact.id),
            Some(&artifact.path),
            "brief has no Acceptance section",
        );
        return;
    };
    let bullets: Vec<&str> = acceptance
        .lines()
        .map(str::trim)
        .filter(|line| line.starts_with('-'))
        .collect();
    if bullets.is_empty() {
        doctor_error(
            errors,
            "acceptance_contract",
            Some("R8"),
            Some(&artifact.id),
            Some(&artifact.path),
            "Acceptance section has no bullets",
        );
        return;
    }
    let mut unstated = 0usize;
    let mut without_verifier = 0usize;
    let gates_has_verifier = gates.as_deref().is_some_and(has_verifier_command);
    for bullet in &bullets {
        let has_state = bullet.contains("[ ]")
            || bullet.contains("[x]")
            || bullet.contains("[~]")
            || bullet.contains("[?]")
            || bullet.contains("[!]");
        if !has_state {
            unstated += 1;
        }
        let bullet_has_verifier = has_verifier_command(bullet);
        if !bullet_has_verifier && !gates_has_verifier {
            without_verifier += 1;
        }
    }
    if unstated > 0 {
        doctor_error(
            errors,
            "acceptance_contract",
            Some("R8"),
            Some(&artifact.id),
            Some(&artifact.path),
            &format!("{unstated} acceptance bullet(s) lack state markers ([ ]/[~]/[?]/[!]/[x])"),
        );
    }
    if without_verifier > 0 {
        doctor_error(
            errors,
            "acceptance_contract",
            Some("R8"),
            Some(&artifact.id),
            Some(&artifact.path),
            &format!(
                "{without_verifier} acceptance bullet(s) lack a delivery-verifier (inline or in Gates)"
            ),
        );
    }
}

fn has_verifier_command(text: &str) -> bool {
    let lower = text.to_ascii_lowercase();
    lower.contains("pytest")
        || lower.contains("cargo ")
        || lower.contains("vibecrafted ")
        || lower.contains("python3 ")
        || lower.contains("python ")
        || lower.contains("bash ")
        || lower.contains(".sh")
        || lower.contains("make ")
        || lower.contains("pre-commit")
        || lower.contains("verify")
        || lower.contains("delivery-verifier")
        || lower.contains("verifier")
}

fn section_body(content: &str, needle: &str) -> Option<String> {
    let needle = needle.to_ascii_lowercase();
    let lines: Vec<&str> = content.lines().collect();
    let mut start = None;
    for (index, line) in lines.iter().enumerate() {
        let trimmed = line.trim().to_ascii_lowercase();
        if trimmed.starts_with('#') && trimmed.contains(&needle) {
            start = Some(index + 1);
            break;
        }
    }
    let start = start?;
    let mut body = Vec::new();
    for line in lines.iter().skip(start) {
        let trimmed = line.trim();
        if trimmed.starts_with("## ") {
            break;
        }
        body.push(*line);
    }
    Some(body.join("\n"))
}

fn brief_needs_design(content: &str) -> bool {
    if let Some(frontmatter) = parse_frontmatter(content)
        && frontmatter
            .get("needs_design")
            .is_some_and(|value| matches!(value.as_str(), "true" | "yes" | "1"))
    {
        return true;
    }
    content.lines().any(|line| {
        let t = line.trim().to_ascii_lowercase();
        t == "needs_design: true" || t.contains("**needs_design**") || t.contains("`needs_design`")
    })
}

fn declared_path(root: &Path, artifact: &ScaffoldArtifactDeclaration) -> ScaffoldResult<PathBuf> {
    Ok(root.join(validate_relative_artifact_path(
        &artifact.path,
        artifact.role,
    )?))
}

fn validate_relative_artifact_path(
    relative: &str,
    role: ScaffoldArtifactRole,
) -> ScaffoldResult<PathBuf> {
    if role == ScaffoldArtifactRole::Dispatch {
        if relative.is_empty() || Path::new(relative).is_absolute() || relative.contains('\\') {
            return Err(ScaffoldError::UnsafePath {
                message: "refusing unsafe scaffold dispatch path".into(),
            });
        }
        let path = Path::new(relative);
        let safe_components = path
            .components()
            .all(|component| matches!(component, Component::Normal(_)));
        if !safe_components || !relative.ends_with(".dispatch.toml") {
            return Err(ScaffoldError::UnsafePath {
                message: "refusing unsafe or non-dispatch scaffold artifact path".into(),
            });
        }
        return Ok(path.to_path_buf());
    }
    validate_relative_markdown_path(relative)
}

fn validate_relative_markdown_path(relative: &str) -> ScaffoldResult<PathBuf> {
    if relative.is_empty() || Path::new(relative).is_absolute() || relative.contains('\\') {
        return Err(ScaffoldError::UnsafePath {
            message: "refusing unsafe scaffold artifact path".into(),
        });
    }
    let path = Path::new(relative);
    if path
        .components()
        .any(|component| !matches!(component, Component::Normal(_)))
        || path.extension().and_then(|extension| extension.to_str()) != Some("md")
    {
        return Err(ScaffoldError::UnsafePath {
            message: "refusing unsafe or non-Markdown scaffold artifact path".into(),
        });
    }
    Ok(path.to_path_buf())
}

fn reject_symlink_path(root: &Path, path: &Path) -> ScaffoldResult<()> {
    if path_has_symlink(root, path) {
        return Err(ScaffoldError::UnsafePath {
            message: "refusing symlinked scaffold artifact path".into(),
        });
    }
    Ok(())
}

fn path_has_symlink(root: &Path, path: &Path) -> bool {
    let Ok(relative) = path.strip_prefix(root) else {
        return true;
    };
    let mut cursor = root.to_path_buf();
    for component in relative.components() {
        cursor.push(component.as_os_str());
        if fs::symlink_metadata(&cursor).is_ok_and(|metadata| metadata.file_type().is_symlink()) {
            return true;
        }
    }
    false
}

fn validate_path_segment(value: &str, label: &str) -> ScaffoldResult<()> {
    if value.is_empty() || value == "." || value == ".." || value.contains(['/', '\\']) {
        return Err(ScaffoldError::UnsafePath {
            message: format!("invalid scaffold {label} path segment"),
        });
    }
    Ok(())
}

/// Real directory, not a symlink. `Path::is_dir` follows links, so alias repos
/// (`vetcoders/vibecrafted-suite`, `local/vibecrafted-suite`) would list every
/// plan again. `FileType::is_dir` does not follow, matching `plans()`.
fn dir_entry_is_real_directory(entry: &fs::DirEntry) -> bool {
    entry.file_type().is_ok_and(|kind| kind.is_dir())
}

fn collect_scaffold_manifest_paths(artifacts_root: &Path, output: &mut Vec<PathBuf>) {
    let Ok(orgs) = fs::read_dir(artifacts_root) else {
        return;
    };
    for org in orgs.flatten().filter(dir_entry_is_real_directory) {
        let Ok(repos) = fs::read_dir(org.path()) else {
            continue;
        };
        for repo in repos.flatten().filter(dir_entry_is_real_directory) {
            let Ok(days) = fs::read_dir(repo.path()) else {
                continue;
            };
            for day in days.flatten().filter(dir_entry_is_real_directory) {
                let plans_root = day.path().join("plans");
                let Ok(plans) = fs::read_dir(plans_root) else {
                    continue;
                };
                for plan in plans.flatten().filter(dir_entry_is_real_directory) {
                    let manifest = plan.path().join("manifest.json");
                    if manifest.is_file() {
                        output.push(manifest);
                    }
                }
            }
        }
    }
}

fn discover_legacy_paths(root: &Path) -> Vec<PathBuf> {
    let mut paths = Vec::new();
    let master = root.join("master-dispatch.md");
    if master.is_file() {
        paths.push(master);
    }
    for directory in ["briefs", "designs", "design-docs"] {
        collect_markdown(&root.join(directory), &mut paths);
    }
    paths
}

fn collect_markdown(root: &Path, output: &mut Vec<PathBuf>) {
    let Ok(entries) = fs::read_dir(root) else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        match entry.file_type() {
            Ok(kind) if kind.is_dir() => collect_markdown(&path, output),
            Ok(kind)
                if kind.is_file()
                    && path.extension().and_then(|extension| extension.to_str()) == Some("md") =>
            {
                output.push(path)
            }
            _ => {}
        }
    }
}

fn relative_string(root: &Path, path: &Path) -> ScaffoldResult<String> {
    Ok(path
        .strip_prefix(root)
        .map_err(|_| ScaffoldError::UnsafePath {
            message: "artifact outside scaffold root".into(),
        })?
        .to_string_lossy()
        .replace('\\', "/"))
}

fn legacy_artifact_id(relative: &str) -> String {
    relative
        .chars()
        .map(|character| {
            if character.is_ascii_alphanumeric() || matches!(character, '.' | '-' | '_') {
                character
            } else {
                '_'
            }
        })
        .collect()
}

fn legacy_role(relative: &str) -> ScaffoldArtifactRole {
    let lower = relative.to_ascii_lowercase();
    if lower == "master-dispatch.md" {
        ScaffoldArtifactRole::WaveAtlas
    } else if lower.starts_with("briefs/") {
        ScaffoldArtifactRole::Brief
    } else if lower.contains("design") {
        ScaffoldArtifactRole::DesignDoc
    } else {
        ScaffoldArtifactRole::Other
    }
}

fn artifact_title(relative: &str, role: ScaffoldArtifactRole) -> String {
    if role == ScaffoldArtifactRole::WaveAtlas {
        return "Wave atlas".into();
    }
    let file = relative.rsplit('/').next().unwrap_or(relative);
    file.strip_suffix(".md")
        .unwrap_or(file)
        .replace(['_', '-'], " ")
}

fn content_hash(bytes: &[u8]) -> String {
    format!("sha256:{:x}", Sha256::digest(bytes))
}

fn portable_scaffold_content(
    content: &str,
    plan_root: &str,
    home: &str,
    repo_root: Option<&str>,
) -> String {
    let mut portable = content.replace(plan_root, "${SCAFFOLD_ROOT}");
    if let Some(repo_root) = repo_root.filter(|value| !value.trim().is_empty()) {
        portable = portable.replace(repo_root, "${REPO_ROOT}");
    }
    portable = portable.replace(home, "${VIBECRAFTED_HOME}");
    portable
        .lines()
        .map(|line| {
            let trimmed = line.trim_start();
            if trimmed.starts_with("baseline_branch:") {
                let indent = &line[..line.len() - trimmed.len()];
                format!("{indent}baseline_branch: <living-tree>")
            } else {
                line.to_string()
            }
        })
        .collect::<Vec<_>>()
        .join("\n")
        + if content.ends_with('\n') { "\n" } else { "" }
}

fn first_private_absolute_path(content: &str) -> Option<String> {
    ["/Users/", "/Volumes/"].into_iter().find_map(|marker| {
        let start = content.find(marker)?;
        let rest = &content[start..];
        let end = rest
            .char_indices()
            .find_map(|(index, character)| {
                (index > 0
                    && (character.is_whitespace()
                        || matches!(character, '`' | '\'' | '"' | ')' | ']' | '}' | ',' | ';')))
                .then_some(index)
            })
            .unwrap_or(rest.len());
        Some(rest[..end].to_string())
    })
}

fn modified_at(path: &Path) -> String {
    fs::metadata(path)
        .and_then(|metadata| metadata.modified())
        .map(|modified| {
            let value: chrono::DateTime<Utc> = modified.into();
            value.to_rfc3339()
        })
        .unwrap_or_default()
}

fn write_lock_path(root: &Path) -> PathBuf {
    root.join(".scaffold-write.lock")
}

fn with_plan_write_lock<T>(
    root: &Path,
    f: impl FnOnce() -> ScaffoldResult<T>,
) -> ScaffoldResult<T> {
    static PLAN_WRITE_LOCKS: Mutex<BTreeMap<PathBuf, Arc<Mutex<()>>>> = Mutex::new(BTreeMap::new());

    let key = root.canonicalize().unwrap_or_else(|_| root.to_path_buf());
    let plan_lock = PLAN_WRITE_LOCKS
        .lock()
        .unwrap_or_else(|p| p.into_inner())
        .entry(key)
        .or_default()
        .clone();
    let _guard = plan_lock.lock().unwrap_or_else(|p| p.into_inner());

    let lock_path = write_lock_path(root);
    reject_symlink_path(root, &lock_path)?;
    let lock_file = OpenOptions::new()
        .create(true)
        .truncate(false)
        .read(true)
        .write(true)
        .open(&lock_path)?;
    lock_file.lock()?;
    f()
}

fn checkpoint_path(root: &Path) -> PathBuf {
    root.join(".scaffold-checkpoints.json")
}
fn changes_path(root: &Path) -> PathBuf {
    root.join(".scaffold-changes.jsonl")
}

fn read_checkpoints(path: &Path) -> CheckpointStore {
    fs::read_to_string(path)
        .ok()
        .and_then(|text| serde_json::from_str(&text).ok())
        .unwrap_or_default()
}

fn write_checkpoints(path: &Path, store: &CheckpointStore) -> ScaffoldResult<()> {
    write_atomic(path, &serde_json::to_vec_pretty(store)?)
}

fn write_atomic(path: &Path, bytes: &[u8]) -> ScaffoldResult<()> {
    let parent = path.parent().unwrap_or_else(|| Path::new("."));
    let file = path
        .file_name()
        .and_then(|name| name.to_str())
        .unwrap_or("scaffold");
    let nonce = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    let temporary = parent.join(format!(".{file}.tmp.{}.{nonce}", std::process::id()));
    let mut output = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&temporary)?;
    output.write_all(bytes)?;
    output.sync_all()?;
    drop(output);
    if let Err(error) = fs::rename(&temporary, path) {
        let _ = fs::remove_file(&temporary);
        return Err(error.into());
    }
    Ok(())
}

fn append_change(root: &Path, change: ScaffoldChange) -> ScaffoldResult<()> {
    let mut file = OpenOptions::new()
        .create(true)
        .append(true)
        .open(changes_path(root))?;
    writeln!(file, "{}", serde_json::to_string(&change)?)?;
    Ok(())
}

fn now_ts() -> String {
    Utc::now().to_rfc3339()
}

fn emit_scaffold_control_event(
    home: &Path,
    kind: &str,
    run_id: &str,
    message: &str,
    payload: serde_json::Value,
) {
    let cp_dir = home.join("control_plane");
    if fs::create_dir_all(&cp_dir).is_err() {
        return;
    }
    let events_path = cp_dir.join("events.jsonl");

    let event = serde_json::json!({
        "ts": now_ts(),
        "run_id": run_id,
        "kind": kind,
        "message": message,
        "payload": payload,
    });

    let Ok(line) = serde_json::to_string(&event) else {
        return;
    };

    if let Ok(mut file) = OpenOptions::new()
        .create(true)
        .append(true)
        .open(events_path)
    {
        let _ = writeln!(file, "{line}");
    }
}

struct MarkdownStatusToken {
    line_start: usize,
    line_content_end: usize,
    mark_offset: usize,
}

fn is_status_mark(byte: u8) -> bool {
    matches!(byte, b' ' | b'x' | b'X' | b'~' | b'!' | b'?')
}

fn markdown_line_spans(content: &str) -> Vec<(usize, usize, usize)> {
    let bytes = content.as_bytes();
    let mut spans = Vec::new();
    let mut pos = 0;
    while pos < bytes.len() {
        if let Some(rel_nl) = bytes[pos..].iter().position(|&b| b == b'\n') {
            let nl = pos + rel_nl;
            let content_end = if nl > pos && bytes[nl - 1] == b'\r' {
                nl - 1
            } else {
                nl
            };
            spans.push((pos, content_end, nl + 1));
            pos = nl + 1;
        } else {
            let content_end = if bytes.len() > pos && bytes[bytes.len() - 1] == b'\r' {
                bytes.len() - 1
            } else {
                bytes.len()
            };
            spans.push((pos, content_end, bytes.len()));
            break;
        }
    }
    spans
}

fn find_frontmatter_close_line(content: &str, spans: &[(usize, usize, usize)]) -> Option<usize> {
    if spans.len() < 2 || &content[spans[0].0..spans[0].1] != "---" {
        return None;
    }
    (1..spans.len()).find(|&idx| &content[spans[idx].0..spans[idx].1] == "---")
}

fn match_fence_open(line: &[u8]) -> Option<(u8, usize)> {
    let mut i = 0;
    while i < line.len() && line[i] == b' ' && i < 4 {
        i += 1;
    }
    if i > 3 || i >= line.len() {
        return None;
    }
    let ch = line[i];
    if ch != b'`' && ch != b'~' {
        return None;
    }
    let mut len = 0;
    while i + len < line.len() && line[i + len] == ch {
        len += 1;
    }
    if len < 3 {
        return None;
    }
    // CommonMark §4.5: backtick fence info string cannot contain backticks.
    if ch == b'`' && line[i + len..].contains(&b'`') {
        return None;
    }
    Some((ch, len))
}

fn is_fence_close(line: &[u8], fence_char: u8, fence_len: usize) -> bool {
    let mut i = 0;
    while i < line.len() && line[i] == b' ' && i < 4 {
        i += 1;
    }
    if i > 3 {
        return false;
    }
    let mut count = 0;
    while i + count < line.len() && line[i + count] == fence_char {
        count += 1;
    }
    if count < fence_len {
        return false;
    }
    line[i + count..].iter().all(|&b| b == b' ' || b == b'\t')
}

struct LineLinkCache {
    limit: usize,
    bracket_scan_end: usize,
    close_for_open: std::collections::HashMap<usize, usize>,
    no_paren_from: usize,
    bad_href: Option<(usize, usize)>,
    no_backtick_from: std::collections::HashMap<usize, usize>,
    no_inline_comment_close_from: usize,
}

impl LineLinkCache {
    fn new(limit: usize) -> Self {
        Self {
            limit,
            bracket_scan_end: 0,
            close_for_open: std::collections::HashMap::new(),
            no_paren_from: limit + 1,
            bad_href: None,
            no_backtick_from: std::collections::HashMap::new(),
            no_inline_comment_close_from: limit + 1,
        }
    }
}

fn find_closing_backticks(
    bytes: &[u8],
    from: usize,
    end: usize,
    run_len: usize,
    cache: Option<&mut LineLinkCache>,
) -> Option<usize> {
    let cache = cache.filter(|c| c.limit == end);
    if let Some(c) = cache.as_deref()
        && let Some(&no_from) = c.no_backtick_from.get(&run_len)
        && from >= no_from
    {
        return None;
    }
    let mut k = from;
    while k < end {
        let b = bytes[k];
        if b == b'\n' {
            return None;
        }
        if b == b'`' {
            let mut close_end = k;
            while close_end < end && bytes[close_end] == b'`' {
                close_end += 1;
            }
            if close_end - k == run_len {
                return Some(k);
            }
            k = close_end;
            continue;
        }
        k += 1;
    }
    if let Some(c) = cache {
        c.no_backtick_from
            .entry(run_len)
            .and_modify(|existing| *existing = (*existing).min(from))
            .or_insert(from);
    }
    None
}

fn is_link_whitespace_at(bytes: &[u8], pos: usize) -> bool {
    let b = bytes[pos];
    if matches!(b, b' ' | b'\t' | b'\n' | 0x0b | 0x0c | b'\r') {
        return true;
    }
    if b == 0xc2 && pos + 1 < bytes.len() && bytes[pos + 1] == 0xa0 {
        return true;
    }
    if b == 0xe2
        && pos + 2 < bytes.len()
        && bytes[pos + 1] == 0x80
        && (bytes[pos + 2] == 0xa8 || bytes[pos + 2] == 0xa9)
    {
        return true;
    }
    false
}

fn match_safe_href_prefix(bytes: &[u8], pos: usize, end: usize) -> usize {
    let slice = &bytes[pos..end];
    if slice.starts_with(b"https://") {
        8
    } else if slice.starts_with(b"http://") || slice.starts_with(b"mailto:") {
        7
    } else if slice.starts_with(b"../") {
        3
    } else if slice.starts_with(b"./") {
        2
    } else if slice.starts_with(b"/") || slice.starts_with(b"#") {
        1
    } else {
        0
    }
}

/// Deterministic inline Markdown link matcher mirrored byte-for-byte with JS
/// `matchInlineLink`: `[label](href)` on one line with non-empty label
/// (allowing inline backtick code spans and skipping escaped characters) and a
/// safe href prefix without whitespace or `)`.
fn match_inline_link(
    bytes: &[u8],
    start: usize,
    end: usize,
    cache: &mut LineLinkCache,
) -> Option<usize> {
    if start >= end || bytes[start] != b'[' {
        return None;
    }
    let use_cache = cache.limit == end;
    let label_end = if use_cache {
        if start >= cache.bracket_scan_end {
            let mut stack = Vec::new();
            let mut k = start;
            while k < end {
                let b = bytes[k];
                if b == b'\n' {
                    break;
                }
                if b == b'\\' && k + 1 < end && bytes[k + 1] != b'\n' {
                    k += 2;
                    continue;
                }
                if b == b'`' {
                    let mut j = k;
                    while j < end && bytes[j] == b'`' {
                        j += 1;
                    }
                    let run_len = j - k;
                    k = find_closing_backticks(bytes, j, end, run_len, Some(cache))
                        .map_or(j, |close| close + run_len);
                    continue;
                }
                if b == b'<' && bytes[k..end].starts_with(b"<!--") {
                    if k + 4 >= cache.no_inline_comment_close_from {
                        k += 4;
                        continue;
                    }
                    if let Some(rel_end) = bytes[k + 4..end].windows(3).position(|w| w == b"-->") {
                        if !bytes[k + 4..k + 4 + rel_end].contains(&b'\n') {
                            k = k + 4 + rel_end + 3;
                            continue;
                        }
                    } else if !bytes[k + 4..end].contains(&b'\n') {
                        cache.no_inline_comment_close_from =
                            cache.no_inline_comment_close_from.min(k + 4);
                    }
                    k += 4;
                    continue;
                }
                if b == b'[' {
                    stack.push(k);
                    k += 1;
                    continue;
                }
                if b == b']' {
                    if let Some(open_idx) = stack.pop() {
                        cache.close_for_open.insert(open_idx, k);
                        if stack.is_empty() {
                            cache.bracket_scan_end = k + 1;
                            break;
                        }
                    }
                    k += 1;
                    continue;
                }
                k += 1;
            }
            if !stack.is_empty() || cache.bracket_scan_end <= start {
                cache.bracket_scan_end = end;
            }
        }
        *cache.close_for_open.get(&start)?
    } else {
        let mut k = start + 1;
        let mut depth = 1usize;
        let mut found = None;
        while k < end {
            let b = bytes[k];
            if b == b'\n' {
                return None;
            }
            if b == b'\\' && k + 1 < end && bytes[k + 1] != b'\n' {
                k += 2;
                continue;
            }
            if b == b'`' {
                let mut j = k;
                while j < end && bytes[j] == b'`' {
                    j += 1;
                }
                let run_len = j - k;
                k = find_closing_backticks(bytes, j, end, run_len, None)
                    .map_or(j, |close| close + run_len);
                continue;
            }
            if b == b'<' && bytes[k..end].starts_with(b"<!--") {
                if let Some(rel_end) = bytes[k + 4..end].windows(3).position(|w| w == b"-->")
                    && !bytes[k + 4..k + 4 + rel_end].contains(&b'\n')
                {
                    k = k + 4 + rel_end + 3;
                    continue;
                }
                k += 4;
                continue;
            }
            if b == b'[' {
                depth += 1;
                k += 1;
                continue;
            }
            if b == b']' {
                depth -= 1;
                if depth == 0 {
                    found = Some(k);
                    break;
                }
                k += 1;
                continue;
            }
            k += 1;
        }
        if depth != 0 {
            return None;
        }
        found?
    };
    if label_end == start + 1 || label_end + 1 >= end || bytes[label_end + 1] != b'(' {
        return None;
    }
    let href_start = label_end + 2;
    if use_cache {
        if href_start >= cache.no_paren_from {
            return None;
        }
        if let Some((bad_start, bad_end)) = cache.bad_href
            && href_start >= bad_start
            && href_start <= bad_end
        {
            return None;
        }
    }
    let prefix_len = match_safe_href_prefix(bytes, href_start, end);
    if prefix_len == 0 {
        return None;
    }
    let allow_bare =
        (prefix_len == 1 && bytes[href_start] == b'/') || prefix_len == 2 || prefix_len == 3;
    let min_href_len = if allow_bare {
        prefix_len
    } else {
        prefix_len + 1
    };
    let mut p = href_start;
    while p < end {
        if bytes[p] == b')' {
            break;
        }
        if is_link_whitespace_at(bytes, p) {
            if use_cache {
                cache.bad_href = Some((href_start, p));
            }
            return None;
        }
        p += 1;
    }
    if p >= end {
        if use_cache && href_start < cache.no_paren_from {
            cache.no_paren_from = href_start;
        }
        return None;
    }
    if bytes[p] != b')' || p - href_start < min_href_len {
        return None;
    }
    Some(p + 1)
}

fn scan_markdown_status_tokens(content: &str) -> Vec<MarkdownStatusToken> {
    let bytes = content.as_bytes();
    let spans = markdown_line_spans(content);
    let body_start_line = find_frontmatter_close_line(content, &spans)
        .map(|idx| idx + 1)
        .unwrap_or(0);

    let mut tokens = Vec::new();
    let mut open_fence: Option<(u8, usize)> = None;
    let mut in_comment = false;
    let mut no_more_comment_close = false;

    for &(line_start, line_content_end, _end) in &spans[body_start_line..] {
        let line = &bytes[line_start..line_content_end];
        if let Some((fc, fl)) = open_fence {
            if is_fence_close(line, fc, fl) {
                open_fence = None;
            }
            continue;
        }

        let mut col = 0;
        let line_len = line.len();
        if in_comment {
            let Some(rel_end) = line.windows(3).position(|w| w == b"-->") else {
                continue;
            };
            in_comment = false;
            col = rel_end + 3;
        } else if let Some(opened) = match_fence_open(line) {
            open_fence = Some(opened);
            continue;
        }

        let mut line_cache: Option<LineLinkCache> = None;
        while col < line_len {
            let b = line[col];
            if b == b'`' {
                let cache = line_cache.get_or_insert_with(|| LineLinkCache::new(line_len));
                let mut j = col;
                while j < line_len && line[j] == b'`' {
                    j += 1;
                }
                let run_len = j - col;
                if let Some(close) = find_closing_backticks(line, j, line_len, run_len, Some(cache))
                {
                    let inner = &line[j..close];
                    if run_len == 1
                        && inner.len() == 3
                        && inner[0] == b'['
                        && is_status_mark(inner[1])
                        && inner[2] == b']'
                    {
                        tokens.push(MarkdownStatusToken {
                            line_start,
                            line_content_end,
                            mark_offset: line_start + j + 1,
                        });
                    }
                    col = close + run_len;
                } else {
                    col = j;
                }
                continue;
            }
            if b == b'<' && line[col..].starts_with(b"<!--") {
                if no_more_comment_close {
                    col += 4;
                    continue;
                }
                let abs_pos = line_start + col;
                let Some(rel_end) = bytes[abs_pos + 4..].windows(3).position(|w| w == b"-->")
                else {
                    no_more_comment_close = true;
                    col += 4;
                    continue;
                };
                let comment_end_abs = abs_pos + 4 + rel_end;
                if comment_end_abs + 3 <= line_content_end {
                    col = comment_end_abs + 3 - line_start;
                    continue;
                }
                in_comment = true;
                break;
            }
            if b == b'[' {
                let cache = line_cache.get_or_insert_with(|| LineLinkCache::new(line_len));
                if let Some(link_end) = match_inline_link(line, col, line_len, cache) {
                    col = link_end;
                    continue;
                }
                if col + 2 < line_len && is_status_mark(line[col + 1]) && line[col + 2] == b']' {
                    tokens.push(MarkdownStatusToken {
                        line_start,
                        line_content_end,
                        mark_offset: line_start + col + 1,
                    });
                    col += 3;
                    continue;
                }
            }
            col += 1;
        }
    }
    tokens
}

fn update_markdown_status(
    content: &str,
    item_id: Option<&str>,
    item_index: Option<usize>,
    status: &str,
) -> String {
    let trimmed = status.trim();
    let new_symbol = match trimmed {
        "done" | "completed" | "checked" | "x" | "X" | "[x]" | "[X]" | "true" => "x",
        "running" | "in_progress" | "in-progress" | "~" | "[~]" => "~",
        "unverified" | "done-unverified" | "?" | "[?]" => "?",
        "blocked" | "!" | "[!]" => "!",
        "" | "todo" | "pending" | "unchecked" | "[ ]" | "false" => " ",
        custom if custom.starts_with('[') && custom.ends_with(']') && custom.len() == 3 => {
            &custom[1..2]
        }
        custom if custom.len() == 1 => custom,
        _ => trimmed,
    };

    let tokens = scan_markdown_status_tokens(content);
    let target = match (item_id, item_index) {
        (Some(id), _) => tokens
            .iter()
            .find(|tok| content[tok.line_start..tok.line_content_end].contains(id)),
        (None, Some(idx)) => tokens.get(idx),
        (None, None) => tokens.first(),
    };

    let mut result = content.to_string();
    if let Some(tok) = target {
        result.replace_range(tok.mark_offset..tok.mark_offset + 1, new_symbol);
    } else if let Some(id) = item_id {
        let eol = if content.contains("\r\n") {
            "\r\n"
        } else {
            "\n"
        };
        if !result.is_empty() && !result.ends_with('\n') {
            result.push_str(eol);
        }
        result.push_str(&format!("- [{new_symbol}] {id}"));
        if content.ends_with('\n') {
            result.push_str(eol);
        }
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn relative_paths_reject_traversal_absolute_and_non_markdown() {
        for path in [
            "",
            "/brief.md",
            "../brief.md",
            "briefs/../brief.md",
            "brief.txt",
            "briefs\\brief.md",
        ] {
            assert!(validate_relative_markdown_path(path).is_err(), "{path}");
        }
        assert_eq!(
            validate_relative_markdown_path("briefs/cut.md").expect("safe"),
            PathBuf::from("briefs/cut.md")
        );
        assert_eq!(
            validate_relative_artifact_path(
                "plan-a.dispatch.toml",
                ScaffoldArtifactRole::Dispatch,
            )
            .expect("safe dispatch"),
            PathBuf::from("plan-a.dispatch.toml")
        );
        assert!(
            validate_relative_artifact_path("plan-a.toml", ScaffoldArtifactRole::Dispatch).is_err()
        );
    }

    #[test]
    fn workspace_health_keeps_identity_drift_visible_but_nonfatal() {
        let mut report = ScaffoldDoctorReport {
            valid: false,
            plan_id: "plan-a".into(),
            plan_root: "/tmp/plan-a".into(),
            artifact_ids: Vec::new(),
            errors: vec![ScaffoldDoctorError {
                code: "identity_mismatch".into(),
                rule: Some("R1".into()),
                artifact_id: None,
                path: None,
                message: "path casing differs".into(),
            }],
        };
        assert!(report.workspace_reviewable());

        report.errors.push(ScaffoldDoctorError {
            code: "missing_required_artifact".into(),
            rule: Some("R2".into()),
            artifact_id: Some("driver".into()),
            path: Some("DRIVER.md".into()),
            message: "missing".into(),
        });
        assert!(!report.workspace_reviewable());
    }

    #[test]
    fn named_baseline_shas_take_only_the_labeled_span() {
        let mut shas = BTreeSet::new();
        extract_named_baseline_shas(
            "- Branch: `fix/foo` @ `69101f2c` (base 27ad70e2). Original baseline `fix/bar @ e6638c68` superseded",
            &mut shas,
        );
        assert_eq!(shas.iter().cloned().collect::<Vec<_>>(), ["e6638c68"]);
    }

    #[test]
    fn authoring_baseline_pair_is_collected() {
        let mut shas = BTreeSet::new();
        extract_named_baseline_shas(
            "The authoring baseline `fix/contract-alignment-to-pr-53` @ `f55fc2d6`/`e6638c68` is **not** an ancestor",
            &mut shas,
        );
        assert_eq!(
            shas.iter().cloned().collect::<Vec<_>>(),
            ["e6638c68", "f55fc2d6"]
        );
    }

    #[test]
    fn baseline_sha_field_is_collected_and_sha256_is_ignored() {
        let mut shas = BTreeSet::new();
        extract_named_baseline_shas(
            "baseline_sha: 1d1669ecace92c4196a7f9bf6e1adc1b7eae6a1f (content sha256:abcdef1)\n",
            &mut shas,
        );
        assert_eq!(
            shas.iter().cloned().collect::<Vec<_>>(),
            ["1d1669ecace92c4196a7f9bf6e1adc1b7eae6a1f"]
        );
    }

    #[test]
    fn files_section_skips_create_only_and_unqualified_names() {
        let mut paths = BTreeMap::new();
        extract_repo_paths_from_text(
            "- Edit: `scripts/build-vibecrafted-release.sh` and a.rs\n- add (or new `tests/tui/test_repo_symlink_free.py`)\n",
            true,
            &mut paths,
        );
        assert_eq!(
            paths.into_iter().collect::<Vec<_>>(),
            [("scripts/build-vibecrafted-release.sh".into(), false)]
        );
    }

    #[test]
    fn files_section_marks_new_and_nowy_suffixes() {
        let mut paths = BTreeMap::new();
        extract_repo_paths_from_text(
            "- `tests/x_new.py` (new)\n- `src/foo.rs` (nowy)\n- Edit: `src/keep.rs`\n",
            true,
            &mut paths,
        );
        assert_eq!(paths.get("tests/x_new.py"), Some(&true));
        assert_eq!(paths.get("src/foo.rs"), Some(&true));
        assert_eq!(paths.get("src/keep.rs"), Some(&false));
    }

    #[test]
    fn update_status_skips_html_comments() {
        let src = "<!-- [x] hidden -->\n- [ ] visible\n";
        let out = update_markdown_status(src, None, Some(0), "x");
        assert_eq!(out, "<!-- [x] hidden -->\n- [x] visible\n");
    }

    #[test]
    fn update_status_skips_closed_yaml_frontmatter() {
        let src = "---\n# [x] hidden\ntitle: Plan\n---\n- [ ] visible\n";
        let out = update_markdown_status(src, None, Some(0), "x");
        assert_eq!(out, "---\n# [x] hidden\ntitle: Plan\n---\n- [x] visible\n");
    }

    #[test]
    fn update_status_treats_unclosed_frontmatter_as_body() {
        let src = "---\n# [x] first\n- [ ] second\n";
        let out = update_markdown_status(src, None, Some(0), "~");
        assert_eq!(out, "---\n# [~] first\n- [ ] second\n");
    }

    #[test]
    fn update_status_skips_fences_and_opaque_inline_code_but_keeps_standalone_backticks() {
        let src = concat!(
            "```md\n- [ ] fenced\n```\n",
            "~~~md\n- [ ] tilde\n~~~\n",
            "Use `foo [x] bar` and `` `[!]` `` and `` `<!-- [x] -->` ``.\n",
            "Standalone `[ ]` then [~] and [?]!\n",
        );
        assert_eq!(
            update_markdown_status(src, None, Some(0), "x"),
            concat!(
                "```md\n- [ ] fenced\n```\n",
                "~~~md\n- [ ] tilde\n~~~\n",
                "Use `foo [x] bar` and `` `[!]` `` and `` `<!-- [x] -->` ``.\n",
                "Standalone `[x]` then [~] and [?]!\n",
            )
        );
        assert_eq!(
            update_markdown_status(src, None, Some(1), "!"),
            concat!(
                "```md\n- [ ] fenced\n```\n",
                "~~~md\n- [ ] tilde\n~~~\n",
                "Use `foo [x] bar` and `` `[!]` `` and `` `<!-- [x] -->` ``.\n",
                "Standalone `[ ]` then [!] and [?]!\n",
            )
        );
        assert_eq!(
            update_markdown_status(src, None, Some(2), "x"),
            concat!(
                "```md\n- [ ] fenced\n```\n",
                "~~~md\n- [ ] tilde\n~~~\n",
                "Use `foo [x] bar` and `` `[!]` `` and `` `<!-- [x] -->` ``.\n",
                "Standalone `[ ]` then [~] and [x]!\n",
            )
        );
    }

    #[test]
    fn update_status_preserves_crlf_and_item_id_lookup() {
        let src =
            "---\r\n# [x] yaml\r\n---\r\n<!-- [x] comment -->\r\n- [ ] T1 first\r\n- [ ] T2 second";
        let by_idx = update_markdown_status(src, None, Some(0), "x");
        assert_eq!(
            by_idx,
            "---\r\n# [x] yaml\r\n---\r\n<!-- [x] comment -->\r\n- [x] T1 first\r\n- [ ] T2 second"
        );
        let by_id = update_markdown_status(src, Some("T2"), None, "~");
        assert_eq!(
            by_id,
            "---\r\n# [x] yaml\r\n---\r\n<!-- [x] comment -->\r\n- [ ] T1 first\r\n- [~] T2 second"
        );
        let appended = update_markdown_status(src, Some("T3"), None, "!");
        assert_eq!(appended, format!("{src}\r\n- [!] T3"));
    }

    #[test]
    fn update_status_handles_comment_inside_inline_code_and_multiline_comment() {
        let src = "Keep `<!-- literal -->` and skip <!--\n[x] multiline\n-->\n- [ ] target\n";
        let out = update_markdown_status(src, None, Some(0), "x");
        assert_eq!(
            out,
            "Keep `<!-- literal -->` and skip <!--\n[x] multiline\n-->\n- [x] target\n"
        );
    }

    #[test]
    fn update_status_multiline_backtick_does_not_swallow_next_line_marker() {
        let src = "Use `foo\n[x] bar`\n- [ ] visible\n";
        assert_eq!(
            update_markdown_status(src, None, Some(0), "~"),
            "Use `foo\n[~] bar`\n- [ ] visible\n"
        );
        assert_eq!(
            update_markdown_status(src, None, Some(1), "x"),
            "Use `foo\n[x] bar`\n- [x] visible\n"
        );
    }

    #[test]
    fn blocker1_gfm_table_escaped_pipe_in_code_span_keeps_index_parity() {
        let src =
            "| Col | Notes |\n| --- | --- |\n| `a \\| [x]` | ok |\n\n- [ ] First\n- [ ] Second\n";
        assert_eq!(scan_markdown_status_tokens(src).len(), 2);
        assert_eq!(
            update_markdown_status(src, None, Some(0), "x"),
            "| Col | Notes |\n| --- | --- |\n| `a \\| [x]` | ok |\n\n- [x] First\n- [ ] Second\n"
        );

        let with_cell_status = "| Status | Code |\n| --- | --- |\n| [x] | `a \\| [x]` |\n\n- [ ] First\n- [ ] Second\n";
        assert_eq!(scan_markdown_status_tokens(with_cell_status).len(), 3);
        assert_eq!(
            update_markdown_status(with_cell_status, None, Some(1), "x"),
            "| Status | Code |\n| --- | --- |\n| [x] | `a \\| [x]` |\n\n- [x] First\n- [ ] Second\n"
        );
    }

    #[test]
    fn blocker2_done_to_todo_space_never_collapses_brackets_or_shifts_index() {
        let start = "- [x] First\n- [ ] Second\n";
        for todo_payload in [" ", "   ", "", "todo", "[ ]"] {
            let toggled = update_markdown_status(start, None, Some(0), todo_payload);
            assert_eq!(
                toggled, "- [ ] First\n- [ ] Second\n",
                "payload {todo_payload:?} must produce [ ] not []"
            );
            let next = update_markdown_status(&toggled, None, Some(0), "~");
            assert_eq!(
                next, "- [~] First\n- [ ] Second\n",
                "second toggle after {todo_payload:?} must still target First"
            );
        }
    }

    #[test]
    fn blocker3_html_comment_split_inside_status_brackets_is_not_a_token() {
        let src = "[<!-- e -->x]\n- [ ] Real\n";
        assert_eq!(scan_markdown_status_tokens(src).len(), 1);
        assert_eq!(
            update_markdown_status(src, None, Some(0), "x"),
            "[<!-- e -->x]\n- [x] Real\n"
        );

        let list_split = "- [<!-- e --> ] Fake\n- [ ] Real\n";
        assert_eq!(scan_markdown_status_tokens(list_split).len(), 1);
        assert_eq!(
            update_markdown_status(list_split, None, Some(0), "x"),
            "- [<!-- e --> ] Fake\n- [x] Real\n"
        );
    }

    #[test]
    fn blocker4_u2028_and_u2029_in_fence_opening_skip_fenced_tokens() {
        for fence in ["~~~", "```"] {
            for sep in ['\u{2028}', '\u{2029}'] {
                let src = format!(
                    "{fence}txt{sep}info\n- [x] Inside fence\n{fence}\n- [ ] After fence\n"
                );
                assert_eq!(
                    scan_markdown_status_tokens(&src).len(),
                    1,
                    "fence={fence} sep={sep:?}"
                );
                let expected = format!(
                    "{fence}txt{sep}info\n- [x] Inside fence\n{fence}\n- [x] After fence\n"
                );
                assert_eq!(
                    update_markdown_status(&src, None, Some(0), "x"),
                    expected,
                    "fence={fence} sep={sep:?}"
                );
            }
        }
    }

    #[test]
    fn blocker5_link_with_status_in_href_and_simple_edges_are_skipped() {
        for src in [
            "[Docs](/docs/[x])\n- [ ] Next\n",
            "[broken [Docs](/docs/[x])\n- [ ] Next\n",
            "[x](/docs)\n- [ ] Next\n",
        ] {
            assert_eq!(scan_markdown_status_tokens(src).len(), 1, "src={src:?}");
            let updated = update_markdown_status(src, None, Some(0), "x");
            assert!(
                updated.ends_with("\n- [x] Next\n"),
                "src={src:?} updated={updated:?}"
            );
        }
        assert_eq!(scan_markdown_status_tokens("[Home](/)\n").len(), 0);
    }

    #[test]
    fn blocker5_nested_brackets_in_link_label_with_status_in_href() {
        let src = "[see [x]](/docs/[x])\n- [ ] Next\n";
        assert_eq!(
            scan_markdown_status_tokens(src).len(),
            1,
            "[see [x]](/docs/[x]) is a single link; neither label [x] nor href [x] is a task token"
        );
        assert_eq!(
            update_markdown_status(src, None, Some(0), "x"),
            "[see [x]](/docs/[x])\n- [x] Next\n"
        );
    }

    #[test]
    fn blocker5_root_slash_link_with_status_like_label_is_skipped() {
        let src = "[x](/)\n- [ ] Next\n";
        assert_eq!(
            scan_markdown_status_tokens(src).len(),
            1,
            "[x](/) is a valid root link and must not be treated as a status token"
        );
        assert_eq!(
            update_markdown_status(src, None, Some(0), "x"),
            "[x](/)\n- [x] Next\n"
        );
    }

    #[test]
    fn blocker5_unbalanced_prefix_before_status_and_link() {
        let src = "[broken [x] [Docs](/docs/[x])\n- [ ] Next\n";
        assert_eq!(scan_markdown_status_tokens(src).len(), 2);
        assert_eq!(
            update_markdown_status(src, None, Some(0), "~"),
            "[broken [~] [Docs](/docs/[x])\n- [ ] Next\n"
        );
        assert_eq!(
            update_markdown_status(src, None, Some(1), "x"),
            "[broken [x] [Docs](/docs/[x])\n- [x] Next\n"
        );
    }

    #[test]
    fn blocker6_u2028_heading_and_fence_inside_closed_html_comment() {
        for src in [
            "# Title\u{2028}sub\n- [ ] Task\n",
            "#\u{2028}sub\n- [ ] Task\n",
            "# Title\u{2029}sub\n- [ ] Task\n",
            "#\u{2029}sub\n- [ ] Task\n",
        ] {
            assert_eq!(scan_markdown_status_tokens(src).len(), 1, "src={src:?}");
            assert!(
                update_markdown_status(src, None, Some(0), "x").ends_with("\n- [x] Task\n"),
                "src={src:?}"
            );
        }

        for src in [
            "<!--\n~~~\n-->\n- [ ] Next task\n",
            "<!--\n```\n-->\n- [ ] Next task\n",
            "<!-- inline ~~~ -->\n- [ ] Next task\n",
            "<!-- inline ``` -->\n- [ ] Next task\n",
        ] {
            assert_eq!(scan_markdown_status_tokens(src).len(), 1, "src={src:?}");
            assert!(
                update_markdown_status(src, None, Some(0), "x").ends_with("\n- [x] Next task\n"),
                "src={src:?}"
            );
        }
    }

    #[test]
    fn round2_link_corner_cases_match_js_scanner_lockstep() {
        for src in [
            "[a \\] b](/docs/[x])\n- [ ] Next\n",
            "[a \\[ b](/docs/[x])\n- [ ] Next\n",
            "[see [a \\] b]](/docs/[x])\n- [ ] Next\n",
            "[code `](` here](/docs/[x])\n- [ ] Next\n",
            "[code `[x]` here](/docs/[x])\n- [ ] Next\n",
            "![[x]](/img/[x].png)\n- [ ] Next\n",
            "[Docs <!-- [x] -->](/docs/[x])\n- [ ] Next\n",
            "[outer [inner](/a)](/b/[x])\n- [ ] Next\n",
            "[Here](./)\n[Up](../)\n[x](./)\n[x](../)\n- [ ] Next\n",
        ] {
            assert_eq!(scan_markdown_status_tokens(src).len(), 1, "src={src:?}");
            assert!(
                update_markdown_status(src, None, Some(0), "x").ends_with("\n- [x] Next\n"),
                "src={src:?}"
            );
        }

        // Multiline comment splitting a link yields 2 tokens ([x] after --> and Next)
        // in exact lockstep with JS scanStatusMatches.
        let split_src = "[Docs <!--\n-->](/docs/[x])\n- [ ] Next\n";
        assert_eq!(scan_markdown_status_tokens(split_src).len(), 2);
        assert_eq!(
            update_markdown_status(split_src, None, Some(1), "x"),
            "[Docs <!--\n-->](/docs/[x])\n- [x] Next\n"
        );
    }

    #[test]
    fn codex_reg1_backtick_info_string_and_reg2_control_bytes_keep_parity() {
        for (src, expected_count) in [
            ("``` `[x]`\n- [ ] Task\n", 2),
            ("``` `[x]` [~]\n- [ ] Task\n", 3),
            ("``` text `[x]`\n- [ ] Task\n", 2),
            ("```` `[x]`\n- [ ] Task\n", 2),
        ] {
            assert_eq!(
                scan_markdown_status_tokens(src).len(),
                expected_count,
                "src={src:?}"
            );
            assert!(
                update_markdown_status(src, None, Some(expected_count - 1), "x")
                    .ends_with("- [x] Task\n"),
                "src={src:?}"
            );
        }

        for src in [
            "- \u{0001}VC<!--c-->S:7: :0\u{0002} Sample\n- [ ] Real\n",
            "- \u{0001}VCS:7: :0\u{0002} Sample\n- [ ] Real\n",
            "---\ntitle: \u{0001}VCS:7: :0\u{0002}\n---\n- [ ] Real\n",
            "```\n\u{0001}VCS:0:x:0\u{0002}\n```\n- [ ] Real\n",
        ] {
            assert_eq!(scan_markdown_status_tokens(src).len(), 1, "src={src:?}");
            assert!(
                update_markdown_status(src, None, Some(0), "x").ends_with("- [x] Real\n"),
                "src={src:?}"
            );
        }

        let adjacent = "\u{0001}[ ]\u{0002}\n- [ ] Real\n";
        assert_eq!(scan_markdown_status_tokens(adjacent).len(), 2);
        assert_eq!(
            update_markdown_status(adjacent, None, Some(0), "x"),
            "\u{0001}[x]\u{0002}\n- [ ] Real\n"
        );

        let multi_inline = "[ ] <!-- c --> [x] <!-- d --> [~]\n";
        assert_eq!(scan_markdown_status_tokens(multi_inline).len(), 3);
        assert_eq!(
            update_markdown_status(multi_inline, None, Some(1), "!"),
            "[ ] <!-- c --> [!] <!-- d --> [~]\n"
        );

        let multiline_adj = "[ ] <!--\n[x]\n--> [~]\n";
        assert_eq!(scan_markdown_status_tokens(multiline_adj).len(), 2);
        assert_eq!(
            update_markdown_status(multiline_adj, None, Some(1), "x"),
            "[ ] <!--\n[x]\n--> [x]\n"
        );

        for src in [
            "[unclosed <!-- ` --> [Docs](/docs/[x])\n- [ ] Real\n",
            "[unclosed <!-- ` --> [a `b`](/docs/[x])\n- [ ] Real\n",
            "[a <!-- ] --> b](/docs/[x])\n- [ ] Real\n",
        ] {
            assert_eq!(scan_markdown_status_tokens(src).len(), 1, "src={src:?}");
            assert!(
                update_markdown_status(src, None, Some(0), "x").ends_with("- [x] Real\n"),
                "src={src:?}"
            );
        }
    }

    #[test]
    fn codex_backtick_cache_not_poisoned_by_trailing_unmatched_backtick() {
        let src_opaque = "[ `foo [x] bar` `\n- [ ] Real\n";
        assert_eq!(
            scan_markdown_status_tokens(src_opaque).len(),
            1,
            "trailing unmatched backtick must not poison opaque `foo [x] bar`"
        );
        assert_eq!(
            update_markdown_status(src_opaque, None, Some(0), "x"),
            "[ `foo [x] bar` `\n- [x] Real\n"
        );

        let src_comment_opaque = "[unclosed <!-- ` --> `foo [x] bar`\n- [ ] Real\n";
        assert_eq!(
            scan_markdown_status_tokens(src_comment_opaque).len(),
            1,
            "backtick inside HTML comment must not poison opaque `foo [x] bar`"
        );
        assert_eq!(
            update_markdown_status(src_comment_opaque, None, Some(0), "x"),
            "[unclosed <!-- ` --> `foo [x] bar`\n- [x] Real\n"
        );

        let src_chip = "[ `[x]` `trailing\n- [ ] Real\n";
        assert_eq!(scan_markdown_status_tokens(src_chip).len(), 2);
        assert_eq!(
            update_markdown_status(src_chip, None, Some(0), "~"),
            "[ `[~]` `trailing\n- [ ] Real\n"
        );

        let src_comment_chip = "[unclosed <!-- ` --> `[x]`\n- [ ] Real\n";
        assert_eq!(scan_markdown_status_tokens(src_comment_chip).len(), 2);
        assert_eq!(
            update_markdown_status(src_comment_chip, None, Some(0), "~"),
            "[unclosed <!-- ` --> `[~]`\n- [ ] Real\n"
        );
    }

    #[test]
    fn codex_dos_linear_time_in_rust() {
        let cases = [
            (
                "50k_open_brackets",
                format!("{}\n- [ ] Real\n", "[".repeat(50_000)),
            ),
            (
                "50k_open_brackets_trailing_link",
                format!("{}x](/docs/[x])\n- [ ] Real\n", "[".repeat(50_000)),
            ),
            (
                "5k_unclosed_paren",
                format!("{}\n- [ ] Real\n", "[a](https://x".repeat(5_000)),
            ),
            (
                "5k_unmatched_bt",
                format!("{}\n- [ ] Real\n", "` `` ".repeat(5_000)),
            ),
            (
                "5k_open_comment",
                format!("{}\n- [ ] Real\n", "[<!-- c -->".repeat(5_000)),
            ),
        ];
        for (name, src) in cases {
            let start = std::time::Instant::now();
            let tokens = scan_markdown_status_tokens(&src);
            let elapsed = start.elapsed();
            assert_eq!(tokens.len(), 1, "{name}");
            assert!(
                elapsed < std::time::Duration::from_millis(500),
                "{name}: took {elapsed:?} (expected <500ms linear)"
            );
        }
    }

    #[test]
    fn codex_dos_residual_quadratic_variants_in_rust() {
        let cases = [
            (
                "5k_href_space_before_paren",
                format!("{} )\n- [ ] Real\n", "[a](https://x".repeat(5_000)),
            ),
            (
                "5k_open_comment_bt",
                format!("{}\n- [ ] Real\n", "[<!-- ` -->".repeat(5_000)),
            ),
            (
                "5k_unclosed_comment_after_open_bracket",
                format!("{}\n- [ ] Real\n", "[<!-- ".repeat(5_000)),
            ),
            (
                "2k_valid_and_ws_href_alternating",
                format!(
                    "{}\n- [ ] Real\n",
                    "[a](https://x) [b](https://y ".repeat(2_000)
                ),
            ),
        ];
        for (name, src) in cases {
            let start = std::time::Instant::now();
            let tokens = scan_markdown_status_tokens(&src);
            let elapsed = start.elapsed();
            assert_eq!(tokens.len(), 1, "{name}");
            assert!(
                elapsed < std::time::Duration::from_millis(500),
                "{name}: took {elapsed:?} (expected <500ms linear)"
            );
        }
    }
}
