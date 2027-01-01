//! Integration tests for `POST /api/scaffold/status` and control event SSE stream bridge.

#![cfg(feature = "ssr")]

use std::fs;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::Duration;

use axum::body::{Body, to_bytes};
use axum::http::{Request, StatusCode, header};
use futures_util::StreamExt;
use leptos::config::{Env, LeptosOptions};
use tower::ServiceExt;
use vibecrafted_server_web::control::api::{SsePace, control_routes_with};
use vibecrafted_server_web::scaffold::api::scaffold_routes;

static ENV_LOCK: Mutex<()> = Mutex::new(());

struct TempHome {
    path: PathBuf,
    _guard: std::sync::MutexGuard<'static, ()>,
}

impl TempHome {
    fn new(label: &str) -> Self {
        let guard = ENV_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        let path = Path::new(env!("CARGO_TARGET_TMPDIR")).join(format!(
            "vc-scaffold-status-{}-{}-{}",
            label,
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0)
        ));
        fs::create_dir_all(&path).expect("create temp home");
        // Scaffold handlers still call `vibecrafted_home()` per request.
        // ENV_LOCK serializes tests in this binary; Drop restores the variable.
        // nosemgrep: rust.lang.security.unsafe-usage.unsafe-usage -- serialized under ENV_LOCK in integration tests
        unsafe {
            std::env::set_var("VIBECRAFTED_HOME", &path);
        }
        Self {
            path,
            _guard: guard,
        }
    }

    fn setup_scaffold_plan(&self, org: &str, repo: &str, day: &str, plan_id: &str) -> PathBuf {
        let plan_dir = self
            .path
            .join("artifacts")
            .join(org)
            .join(repo)
            .join(day)
            .join("plans")
            .join(plan_id);
        fs::create_dir_all(&plan_dir).expect("create plan dir");

        let manifest = serde_json::json!({
            "schema_version": "1",
            "org": org,
            "repo": repo,
            "day": day,
            "plan_id": plan_id,
            "created_at": "2026-07-28T08:00:00Z",
            "artifacts": [
                {
                    "id": "tracker",
                    "path": "tracker.md",
                    "role": "tracker",
                    "editable": true,
                    "required": true
                }
            ]
        });
        fs::write(
            plan_dir.join("manifest.json"),
            serde_json::to_string_pretty(&manifest).unwrap(),
        )
        .expect("write manifest");

        let tracker_md = format!(
            "---\nplan_id: {plan_id}\nsession_id: test-session\nrole: tracker\nagent: grok\ndate: 2026-07-28\nproject: {org}/{repo}\n---\n\n# Tracker\n\n- [ ] T1 First item\n- [ ] T2 Second item\n"
        );
        fs::write(plan_dir.join("tracker.md"), tracker_md).expect("write tracker.md");

        plan_dir
    }

    fn events_path(&self) -> PathBuf {
        self.path.join("control_plane").join("events.jsonl")
    }
}

impl Drop for TempHome {
    fn drop(&mut self) {
        // nosemgrep: rust.lang.security.unsafe-usage.unsafe-usage -- serialized under ENV_LOCK in integration tests
        unsafe {
            std::env::remove_var("VIBECRAFTED_HOME");
        }
        let _ = fs::remove_dir_all(&self.path);
    }
}

fn test_app(home: &std::path::Path) -> axum::Router {
    let opts = LeptosOptions::builder()
        .output_name("vibecrafted-server-web-test")
        .site_root("target/site-test")
        .site_pkg_dir("pkg")
        .env(Env::PROD)
        .site_addr("127.0.0.1:0".parse::<SocketAddr>().expect("addr"))
        .reload_port(0)
        .build();
    axum::Router::new()
        .merge(scaffold_routes())
        .merge(control_routes_with(
            home,
            SsePace {
                poll: Duration::from_millis(50),
                keepalive: Duration::from_millis(200),
            },
        ))
        .with_state(opts)
}

async fn collect_sse_until(
    body: Body,
    mut pred: impl FnMut(&str) -> bool,
    timeout: Duration,
) -> String {
    let mut collected = String::new();
    let mut stream = body.into_data_stream();
    let deadline = tokio::time::Instant::now() + timeout;
    loop {
        let remaining = deadline.saturating_duration_since(tokio::time::Instant::now());
        if remaining.is_zero() {
            break;
        }
        match tokio::time::timeout(remaining, stream.next()).await {
            Ok(Some(Ok(chunk))) => {
                let text = String::from_utf8_lossy(&chunk);
                collected.push_str(&text);
                if pred(&collected) {
                    break;
                }
            }
            Ok(Some(Err(err))) => panic!("body stream error: {err}"),
            Ok(None) => break,
            Err(_) => break,
        }
    }
    collected
}

#[tokio::test]
async fn post_scaffold_status_updates_disk_and_emits_control_event_sse() {
    let home = TempHome::new("scaffold-status");
    let plan_dir = home.setup_scaffold_plan("vetcoders", "vibecrafted", "2026_0728", "plan-alpha");

    let app = test_app(&home.path);
    let store = control_core::ScaffoldArtifactStore::new(&home.path);
    let initial_hash = store
        .workspace("vetcoders", "vibecrafted", "2026_0728", Some("plan-alpha"))
        .expect("workspace")
        .artifacts[0]
        .content_hash
        .clone();

    // 1. Post typed status update via JSON to /api/scaffold/status with expected_hash
    let payload = serde_json::json!({
        "org": "vetcoders",
        "repo": "vibecrafted",
        "day": "2026_0728",
        "plan_id": "plan-alpha",
        "artifact_id": "tracker",
        "item_index": 0,
        "status": "x",
        "expected_hash": initial_hash
    });

    let req = Request::builder()
        .method("POST")
        .uri("/api/scaffold/status")
        .header(header::CONTENT_TYPE, "application/json")
        .body(Body::from(payload.to_string()))
        .unwrap();

    let response = app.clone().oneshot(req).await.expect("post status");
    let status_code = response.status();
    let etag_header = response
        .headers()
        .get(header::ETAG)
        .and_then(|v| v.to_str().ok())
        .map(str::to_string);
    let body_bytes = to_bytes(response.into_body(), usize::MAX)
        .await
        .expect("body bytes");
    let body_str = String::from_utf8_lossy(&body_bytes);
    assert_eq!(
        status_code,
        StatusCode::OK,
        "Expected 200 OK from /api/scaffold/status, got {status_code}: {body_str}"
    );

    let res_json: serde_json::Value =
        serde_json::from_slice(&body_bytes).expect("parse json response");
    assert_eq!(res_json["status"], "ok");
    let new_hash = res_json["artifact"]["content_hash"]
        .as_str()
        .expect("artifact.content_hash");
    assert_eq!(res_json["etag"].as_str(), Some(new_hash));
    assert_eq!(
        etag_header.as_deref(),
        Some(format!("\"{new_hash}\"").as_str()),
        "ETag response header must carry the updated revision"
    );

    // 2. Verify tracker.md on disk was updated to [x]
    let updated_tracker = fs::read_to_string(plan_dir.join("tracker.md")).expect("read tracker.md");
    assert!(
        updated_tracker.contains("- [x] T1 First item"),
        "tracker.md should have [x] for T1, got:\n{updated_tracker}"
    );

    // 3. Verify .scaffold-changes.jsonl
    let changes_path = plan_dir.join(".scaffold-changes.jsonl");
    assert!(changes_path.is_file(), ".scaffold-changes.jsonl must exist");
    let changes_content = fs::read_to_string(&changes_path).expect("read changes");
    assert!(changes_content.contains("\"action\":\"status\""));

    // 4. Verify control_plane/events.jsonl contains scaffold.status.updated
    let events_path = home.events_path();
    assert!(events_path.is_file(), "events.jsonl must exist");
    let events_content = fs::read_to_string(&events_path).expect("read events");
    assert!(
        events_content.contains("scaffold.status.updated"),
        "events.jsonl must contain scaffold.status.updated, got:\n{events_content}"
    );
    assert!(events_content.contains("plan-alpha"));

    // 5. Connect to GET /api/control/events SSE stream and verify event delivery
    let sse_req = Request::builder()
        .uri("/api/control/events")
        .body(Body::empty())
        .unwrap();

    let sse_res = app.oneshot(sse_req).await.expect("sse request");
    assert_eq!(sse_res.status(), StatusCode::OK);

    let body = collect_sse_until(
        sse_res.into_body(),
        |s| s.contains("scaffold.status.updated"),
        Duration::from_secs(3),
    )
    .await;

    assert!(
        body.contains("scaffold.status.updated"),
        "SSE stream should deliver scaffold.status.updated event, got:\n{body}"
    );
}

#[tokio::test]
async fn post_scaffold_status_enforces_optimistic_concurrency_and_if_match() {
    let home = TempHome::new("scaffold-status-lock");
    let plan_dir = home.setup_scaffold_plan("vetcoders", "vibecrafted", "2026_0728", "plan-lock");
    let app = test_app(&home.path);
    let store = control_core::ScaffoldArtifactStore::new(&home.path);
    let initial_tracker = fs::read_to_string(plan_dir.join("tracker.md")).expect("initial");
    let h0 = store
        .workspace("vetcoders", "vibecrafted", "2026_0728", Some("plan-lock"))
        .expect("workspace")
        .artifacts[0]
        .content_hash
        .clone();

    // 1. Missing both expected_hash and If-Match -> 409 Conflict, disk and events untouched.
    let missing_payload = serde_json::json!({
        "org": "vetcoders",
        "repo": "vibecrafted",
        "day": "2026_0728",
        "plan_id": "plan-lock",
        "artifact_id": "tracker",
        "item_index": 0,
        "status": "x"
    });
    let res = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/scaffold/status")
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from(missing_payload.to_string()))
                .unwrap(),
        )
        .await
        .expect("missing hash request");
    assert_eq!(res.status(), StatusCode::CONFLICT);
    assert_eq!(
        fs::read_to_string(plan_dir.join("tracker.md")).expect("read"),
        initial_tracker
    );
    assert!(!home.events_path().exists());

    // 2. Wildcard If-Match: * -> 400 Bad Request.
    let res = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/scaffold/status")
                .header(header::CONTENT_TYPE, "application/json")
                .header(header::IF_MATCH, "*")
                .body(Body::from(missing_payload.to_string()))
                .unwrap(),
        )
        .await
        .expect("wildcard if-match");
    assert_eq!(res.status(), StatusCode::BAD_REQUEST);

    // 3. Disagreeing expected_hash and If-Match -> 400 Bad Request.
    let disagree_payload = serde_json::json!({
        "org": "vetcoders",
        "repo": "vibecrafted",
        "day": "2026_0728",
        "plan_id": "plan-lock",
        "artifact_id": "tracker",
        "item_index": 0,
        "status": "x",
        "expected_hash": h0
    });
    let res = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/scaffold/status")
                .header(header::CONTENT_TYPE, "application/json")
                .header(header::IF_MATCH, "\"sha256:other\"")
                .body(Body::from(disagree_payload.to_string()))
                .unwrap(),
        )
        .await
        .expect("disagree request");
    assert_eq!(res.status(), StatusCode::BAD_REQUEST);

    // 4. Valid If-Match (weak/quoted form) without body expected_hash succeeds and returns ETag H1.
    let res = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/scaffold/status")
                .header(header::CONTENT_TYPE, "application/json")
                .header(header::IF_MATCH, format!("W/\"{h0}\""))
                .body(Body::from(missing_payload.to_string()))
                .unwrap(),
        )
        .await
        .expect("if-match update");
    assert_eq!(res.status(), StatusCode::OK);
    let etag_h1 = res
        .headers()
        .get(header::ETAG)
        .and_then(|v| v.to_str().ok())
        .expect("ETag header")
        .to_string();
    let body_h1: serde_json::Value =
        serde_json::from_slice(&to_bytes(res.into_body(), usize::MAX).await.unwrap()).unwrap();
    let h1 = body_h1["artifact"]["content_hash"]
        .as_str()
        .expect("h1")
        .to_string();
    assert_eq!(etag_h1, format!("\"{h1}\""));
    assert_eq!(body_h1["etag"].as_str(), Some(h1.as_str()));

    // 5. Replaying stale H0 after H1 landed -> 409 Conflict without overwriting disk.
    let stale_payload = serde_json::json!({
        "org": "vetcoders",
        "repo": "vibecrafted",
        "day": "2026_0728",
        "plan_id": "plan-lock",
        "artifact_id": "tracker",
        "item_index": 1,
        "status": "~",
        "expected_hash": h0
    });
    let res = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/scaffold/status")
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from(stale_payload.to_string()))
                .unwrap(),
        )
        .await
        .expect("stale h0");
    assert_eq!(res.status(), StatusCode::CONFLICT);
    let after_stale = fs::read_to_string(plan_dir.join("tracker.md")).expect("read");
    assert!(after_stale.contains("- [x] T1 First item"));
    assert!(after_stale.contains("- [ ] T2 Second item"));

    // 6. Chaining H1 via If-Match updates item 1 to [~].
    let chain_payload = serde_json::json!({
        "org": "vetcoders",
        "repo": "vibecrafted",
        "day": "2026_0728",
        "plan_id": "plan-lock",
        "artifact_id": "tracker",
        "item_index": 1,
        "status": "~"
    });
    let res = app
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/scaffold/status")
                .header(header::CONTENT_TYPE, "application/json")
                .header(header::IF_MATCH, etag_h1)
                .body(Body::from(chain_payload.to_string()))
                .unwrap(),
        )
        .await
        .expect("chain h1 -> h2");
    assert_eq!(res.status(), StatusCode::OK);
    let final_tracker = fs::read_to_string(plan_dir.join("tracker.md")).expect("read");
    assert!(final_tracker.contains("- [x] T1 First item"));
    assert!(final_tracker.contains("- [~] T2 Second item"));
}

#[tokio::test]
async fn post_scaffold_artifact_prefers_content_json_to_preserve_exact_line_endings() {
    let home = TempHome::new("scaffold-artifact-content-json");
    let plan_dir = home.setup_scaffold_plan("vetcoders", "vibecrafted", "2026_0728", "plan-eol");
    let app = test_app(&home.path);
    let store = control_core::ScaffoldArtifactStore::new(&home.path);
    let tracker_path = plan_dir.join("tracker.md");

    // 1. Simulate real browser form submission where HTML urlencoded serialization
    //    normalized every LF in `content` to CRLF, while `content_json` carries the
    //    exact JSON-encoded raw string (zero raw CR/LF bytes in transit).
    let h0 = store
        .workspace("vetcoders", "vibecrafted", "2026_0728", Some("plan-eol"))
        .expect("workspace")
        .artifacts[0]
        .content_hash
        .clone();
    let exact_raw = "\n# Title\n- [ ] LF line\r\n- [ ] CRLF line\n";
    let browser_mangled_content = exact_raw.replace("\r\n", "\n").replace('\n', "\r\n");
    let content_json = serde_json::to_string(exact_raw).expect("json string");
    assert!(!content_json.contains('\n') && !content_json.contains('\r'));

    let encoded = serde_urlencoded::to_string([
        ("org", "vetcoders"),
        ("repo", "vibecrafted"),
        ("day", "2026_0728"),
        ("plan_id", "plan-eol"),
        ("artifact_id", "tracker"),
        ("expected_hash", h0.as_str()),
        ("content", browser_mangled_content.as_str()),
        ("content_json", content_json.as_str()),
    ])
    .expect("urlencode");

    let res = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/scaffold/artifact")
                .header(header::CONTENT_TYPE, "application/x-www-form-urlencoded")
                .body(Body::from(encoded))
                .unwrap(),
        )
        .await
        .expect("post artifact");
    assert_eq!(res.status(), StatusCode::SEE_OTHER);
    assert_eq!(
        fs::read(&tracker_path).expect("read exact bytes"),
        exact_raw.as_bytes(),
        "save_artifact must persist exact LF/CRLF bytes from content_json, not browser-mangled content"
    );

    // 2. Malformed content_json must fail closed with 400 Bad Request and leave disk untouched.
    let h1 = store
        .workspace("vetcoders", "vibecrafted", "2026_0728", Some("plan-eol"))
        .expect("workspace")
        .artifacts[0]
        .content_hash
        .clone();
    let bad_encoded = serde_urlencoded::to_string([
        ("org", "vetcoders"),
        ("repo", "vibecrafted"),
        ("day", "2026_0728"),
        ("plan_id", "plan-eol"),
        ("artifact_id", "tracker"),
        ("expected_hash", h1.as_str()),
        ("content", "fallback should not be written"),
        ("content_json", "{not-a-json-string"),
    ])
    .expect("urlencode bad");
    let res = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/scaffold/artifact")
                .header(header::CONTENT_TYPE, "application/x-www-form-urlencoded")
                .body(Body::from(bad_encoded))
                .unwrap(),
        )
        .await
        .expect("post bad content_json");
    assert_eq!(res.status(), StatusCode::BAD_REQUEST);
    assert_eq!(
        fs::read(&tracker_path).expect("disk unchanged after 400"),
        exact_raw.as_bytes()
    );

    // 3. No-JS fallback (no content_json field) still writes `content` normally.
    let no_js_encoded = serde_urlencoded::to_string([
        ("org", "vetcoders"),
        ("repo", "vibecrafted"),
        ("day", "2026_0728"),
        ("plan_id", "plan-eol"),
        ("artifact_id", "tracker"),
        ("expected_hash", h1.as_str()),
        ("content", "# Plain fallback\n"),
    ])
    .expect("urlencode fallback");
    let res = app
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/scaffold/artifact")
                .header(header::CONTENT_TYPE, "application/x-www-form-urlencoded")
                .body(Body::from(no_js_encoded))
                .unwrap(),
        )
        .await
        .expect("post no-js fallback");
    assert_eq!(res.status(), StatusCode::SEE_OTHER);
    assert_eq!(
        fs::read_to_string(&tracker_path).expect("read fallback"),
        "# Plain fallback\n"
    );
}
