"""Contract & regression tests for control-plane sync perf and unified frame open.

Covers:
1. Unchanged settled snapshots keep ``settlement["revision"]`` and skip redundant
   ``_write_run_snapshot`` / ``persist_settlement_to_meta`` fsync rewrites, while
   never skipping revision adoption when a settled snapshot lacks positive revision.
2. ``collect_lifecycle_activity()`` skips storage maintenance and prunes old
   ``YYYY_MMDD`` day directories while still discovering recent cold launcher-only
   runs and refreshing known meta files.
3. Stale ``*.lock`` files never regress a completed run back to ``running`` during
   the lock-cleanup window across ``lookup_run()``, ``collect_lifecycle_activity()``,
   and full ``sync_state()``.
4. Scoped ``sync_state(only_run_id=...)`` skips full ``artifacts/`` walks when the
   target run is already known, refreshes known meta files on completion, discovers
   same-directory metadata-only child rounds, and falls back to full scan for cold
   legacy-only runs.
5. ``frame_sdk.open_frame_session()`` routes straight into a running unified
   Vibecrafted Nightly / Stable app ONLY when the bundle advertises
   ``VCFrameOpenURLSupported``, the session matches the Swift URL grammar, and the
   session already exists in ``vc-frame list-sessions``; otherwise it falls back
   cleanly to ``vc-terminal``.

𝚅𝚒𝚋𝚎𝚌𝚛𝚊𝚏𝚝𝚎𝚍. with AI Agents by Vetcoders (c)2024-2026 LibraxisAI
"""

from __future__ import annotations

import datetime as dt
import json
import os
import plistlib
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from vibecrafted_core import control_plane, frame_sdk, run_board


def _now_iso(delta_seconds: int = 0) -> str:
    return (
        dt.datetime.now(tz=dt.UTC) + dt.timedelta(seconds=delta_seconds)
    ).isoformat()


def _seed_settled_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_id: str = "just-270102-010101-11111",
    *,
    with_launcher_meta: bool = False,
) -> tuple[Path, Path]:
    home = tmp_path / ".vibecrafted"
    monkeypatch.setenv("VIBECRAFTED_HOME", str(home))
    now_iso = _now_iso()

    runtime_dir = home / "control_plane" / "runtime_runs" / run_id
    runtime_dir.mkdir(parents=True, exist_ok=True)
    runtime_meta = runtime_dir / "meta.json"
    meta_body = {
        "run_id": run_id,
        "agent": "codex",
        "skill": "justdo",
        "skill_code": "just",
        "status": "completed",
        "state": "completed",
        "exit_code": 0,
        "liveness": "terminal",
        "started_at": now_iso,
        "updated_at": now_iso,
        "completed_at": now_iso,
        "root": str(tmp_path / "repo"),
        "settlement_revision": 1,
    }
    runtime_meta.write_text(json.dumps(meta_body), encoding="utf-8")

    if with_launcher_meta:
        today_dir = dt.datetime.now().strftime("%Y_%m%d")
        launcher_meta = (
            home
            / "artifacts"
            / "org"
            / "repo"
            / today_dir
            / "reports"
            / f"{run_id}.meta.json"
        )
        launcher_meta.parent.mkdir(parents=True, exist_ok=True)
        launcher_meta.write_text(json.dumps(meta_body), encoding="utf-8")

    events_path = home / "control_plane" / "events.jsonl"
    events_path.parent.mkdir(parents=True, exist_ok=True)
    events_path.write_text(
        json.dumps(
            {
                "ts": now_iso,
                "run_id": run_id,
                "kind": "spawn-update",
                "payload": {
                    "agent": "codex",
                    "skill": "justdo",
                    "state": "completed",
                    "status": "completed",
                    "exit_code": 0,
                    "root": str(tmp_path / "repo"),
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return home, runtime_meta


def test_sync_state_preserves_settlement_revision_and_skips_unchanged_snapshot_rewrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, _ = _seed_settled_snapshot(tmp_path, monkeypatch, with_launcher_meta=True)
    run_id = "just-270102-010101-11111"

    # First pass materializes snapshot + revision.
    control_plane.sync_state(include_orphans=False)
    snap_path = home / "control_plane" / "runs" / f"{run_id}.json"
    first_snap = json.loads(snap_path.read_text(encoding="utf-8"))
    assert first_snap.get("settlement", {}).get("revision") == first_snap.get(
        "settlement_revision"
    )
    assert isinstance(first_snap["settlement"]["revision"], int)
    assert first_snap["settlement"]["revision"] >= 1

    # Second pass with identical inputs must NOT rewrite the snapshot or runtime meta.
    writes: list[str] = []
    real_write = control_plane._write_run_snapshot

    def spy_write(path: Path, previous, payload):
        writes.append(path.stem)
        return real_write(path, previous, payload)

    monkeypatch.setattr(control_plane, "_write_run_snapshot", spy_write)
    control_plane.sync_state(include_orphans=False)

    assert writes == [], f"Expected zero redundant snapshot rewrites, got: {writes}"


def test_sync_state_does_not_skip_revision_adoption_when_settled_revision_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, runtime_meta = _seed_settled_snapshot(
        tmp_path,
        monkeypatch,
        run_id="just-270102-010102-11112",
        with_launcher_meta=True,
    )
    run_id = "just-270102-010102-11112"
    # Seed a legacy pre-revision completed snapshot directly (no ledger entry yet).
    control_plane.sync_state(include_orphans=False)
    snap_path = home / "control_plane" / "runs" / f"{run_id}.json"
    legacy_snap = json.loads(snap_path.read_text(encoding="utf-8"))
    legacy_snap.pop("settlement_revision", None)
    if isinstance(legacy_snap.get("settlement"), dict):
        legacy_snap["settlement"].pop("revision", None)
    snap_path.write_text(json.dumps(legacy_snap), encoding="utf-8")
    meta_doc = json.loads(runtime_meta.read_text(encoding="utf-8"))
    meta_doc.pop("settlement_revision", None)
    meta_doc.pop("settlement", None)
    runtime_meta.write_text(json.dumps(meta_doc), encoding="utf-8")
    ledger_dir = home / "control_plane" / "settlement"
    if ledger_dir.exists():
        for p in ledger_dir.rglob("*"):
            if p.is_file():
                p.unlink()

    # Next sync MUST adopt a positive settlement revision rather than skipping.
    control_plane.sync_state(include_orphans=False)
    migrated = json.loads(snap_path.read_text(encoding="utf-8"))
    assert isinstance(migrated.get("settlement", {}).get("revision"), int)
    assert migrated["settlement"]["revision"] >= 1


def test_collect_lifecycle_activity_discovers_cold_recent_launcher_run_and_prunes_old_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / ".vibecrafted"
    monkeypatch.setenv("VIBECRAFTED_HOME", str(home))
    now_iso = _now_iso()
    today_dir = dt.datetime.now().strftime("%Y_%m%d")

    # Cold recent launcher-only running meta (no lock, no events, no snapshot yet).
    recent_meta = (
        home
        / "artifacts"
        / "org"
        / "repo"
        / today_dir
        / "reports"
        / "cold-270102-010103-11113.meta.json"
    )
    recent_meta.parent.mkdir(parents=True, exist_ok=True)
    recent_meta.write_text(
        json.dumps(
            {
                "run_id": "cold-270102-010103-11113",
                "agent": "codex",
                "skill_code": "just",
                "status": "running",
                "started_at": now_iso,
                "updated_at": now_iso,
                "root": str(tmp_path / "repo"),
                "launcher_pid": os.getpid(),
            }
        ),
        encoding="utf-8",
    )

    # Ancient day directory that must be pruned on activity polling.
    old_meta = (
        home
        / "artifacts"
        / "org"
        / "repo"
        / "2025_0101"
        / "reports"
        / "ancient-250101-000000-00001.meta.json"
    )
    old_meta.parent.mkdir(parents=True, exist_ok=True)
    old_meta.write_text(
        json.dumps(
            {
                "run_id": "ancient-250101-000000-00001",
                "agent": "codex",
                "skill_code": "just",
                "status": "running",
                "started_at": now_iso,
                "updated_at": now_iso,
                "root": str(tmp_path / "repo"),
                "launcher_pid": os.getpid(),
            }
        ),
        encoding="utf-8",
    )

    def fail_maintenance():
        raise AssertionError(
            "collect_lifecycle_activity must not run storage maintenance"
        )

    monkeypatch.setattr(
        control_plane, "_maintain_runtime_run_storage", fail_maintenance
    )

    result = run_board.collect_lifecycle_activity()
    lane_ids = {lane["run_id"] for lane in result["lanes"]}
    assert "cold-270102-010103-11113" in lane_ids
    assert "ancient-250101-000000-00001" not in lane_ids
    assert result["summary"]["running"] == 1


@pytest.mark.parametrize("old_run", [False, True])
@pytest.mark.parametrize("intermediate_fullsync", [True, False])
def test_lock_window_never_regresses_completed_run_back_to_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    old_run: bool,
    intermediate_fullsync: bool,
) -> None:
    home = tmp_path / ".vibecrafted"
    monkeypatch.setenv("VIBECRAFTED_HOME", str(home))
    run_id = "just-270102-040404-44444"
    root = str(tmp_path / "repo")
    base = -3600 if old_run else -5
    day_dir = "2025_0101" if old_run else dt.datetime.now().strftime("%Y_%m%d")

    reports_dir = home / "artifacts" / "org" / "repo" / day_dir / "reports"
    reports_dir.mkdir(parents=True)
    runtime_dir = home / "control_plane" / "runtime_runs" / run_id

    def write_meta(status: str, updated_at: str, **extra: object) -> None:
        body = json.dumps(
            {
                "run_id": run_id,
                "agent": "codex",
                "skill_code": "just",
                "status": status,
                "started_at": _now_iso(base - 60),
                "updated_at": updated_at,
                "root": root,
                "launcher_pid": os.getpid(),
                **extra,
            }
        )
        (reports_dir / f"{run_id}.meta.json").write_text(body, encoding="utf-8")
        runtime_dir.mkdir(parents=True, exist_ok=True)
        (runtime_dir / "meta.json").write_text(body, encoding="utf-8")

    write_meta("running", _now_iso(base))
    lock_dir = home / "locks" / "org" / "repo"
    lock_dir.mkdir(parents=True)
    lock_file = lock_dir / f"{run_id}.lock"
    lock_file.write_text(
        f"run_id={run_id}\nagent=codex\nskill=just\nroot={root}\n"
        f"status=running\nstarted={_now_iso(base - 60)}\n",
        encoding="utf-8",
    )

    control_plane.sync_state()
    initial = control_plane.lookup_run(run_id)
    assert initial is not None and initial["state"] == "running"

    time.sleep(0.05)
    write_meta(
        "completed",
        _now_iso(),
        exit_code=0,
        completed_at=_now_iso(),
        liveness="terminal",
    )
    if intermediate_fullsync:
        control_plane.sync_state()
        snap = control_plane.lookup_run_snapshot(run_id)
        assert snap is not None and snap["state"] == "completed"

    # While lock still exists, neither lookup_run nor collect_lifecycle_activity
    # nor a subsequent sync_state may regress the run back to running.
    looked = control_plane.lookup_run(run_id)
    assert looked is not None and looked["state"] == "completed"
    assert looked["exit_code"] == 0

    run_board.collect_lifecycle_activity()
    snap_after_tick = control_plane.lookup_run_snapshot(run_id)
    assert snap_after_tick is not None and snap_after_tick["state"] == "completed"

    control_plane.sync_state()
    after_sync = control_plane.lookup_run(run_id)
    assert after_sync is not None and after_sync["state"] == "completed"

    # After lock removal, repeated lookups still return completed.
    lock_file.unlink()
    after_unlock = control_plane.lookup_run(run_id)
    assert after_unlock is not None and after_unlock["state"] == "completed"
    assert after_unlock["exit_code"] == 0


def test_scoped_sync_state_skips_artifacts_walk_when_run_already_known(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_settled_snapshot(tmp_path, monkeypatch, run_id="just-270102-020202-22222")
    run_id = "just-270102-020202-22222"

    def fail_meta_walk(**_kwargs):
        raise AssertionError(
            "scoped sync_state must not walk artifacts/ when target run is already resolved"
        )

    monkeypatch.setattr(control_plane, "_iter_meta_files", fail_meta_walk)

    found = control_plane.lookup_run(run_id)
    assert found is not None
    assert found["run_id"] == run_id


def test_scoped_lookup_refreshes_known_meta_on_completion_and_discovers_child_rounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / ".vibecrafted"
    monkeypatch.setenv("VIBECRAFTED_HOME", str(home))
    run_id = "meta-270102-050505-55555"
    child_id = f"{run_id}-r1"
    reports_dir = home / "artifacts" / "org" / "repo" / "2027_0102" / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    meta_path = reports_dir / f"{run_id}.meta.json"

    meta_path.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "agent": "codex",
                "skill_code": "just",
                "status": "running",
                "started_at": _now_iso(-10),
                "updated_at": _now_iso(-5),
                "root": str(tmp_path / "repo"),
                "launcher_pid": os.getpid(),
            }
        ),
        encoding="utf-8",
    )

    first = control_plane.lookup_run(run_id)
    assert first is not None and first["state"] == "running"

    # Update parent meta to completed and add a metadata-only child round in the same reports dir.
    meta_path.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "agent": "codex",
                "skill_code": "just",
                "status": "completed",
                "exit_code": 0,
                "liveness": "terminal",
                "started_at": _now_iso(-10),
                "updated_at": _now_iso(),
                "completed_at": _now_iso(),
                "root": str(tmp_path / "repo"),
                "launcher_pid": os.getpid(),
            }
        ),
        encoding="utf-8",
    )
    (reports_dir / f"{child_id}.meta.json").write_text(
        json.dumps(
            {
                "run_id": child_id,
                "agent": "codex",
                "skill_code": "just",
                "status": "completed",
                "exit_code": 0,
                "liveness": "terminal",
                "started_at": _now_iso(-8),
                "updated_at": _now_iso(),
                "completed_at": _now_iso(),
                "root": str(tmp_path / "repo"),
                "launcher_pid": os.getpid(),
            }
        ),
        encoding="utf-8",
    )

    # Full artifacts walk must NOT be needed on the second scoped lookup!
    def fail_meta_walk(**_kwargs):
        raise AssertionError(
            "second scoped lookup should refresh known meta path without full artifacts walk"
        )

    monkeypatch.setattr(control_plane, "_iter_meta_files", fail_meta_walk)

    control_plane.sync_state(only_run_id=run_id)
    parent_snap = control_plane.lookup_run_snapshot(run_id)
    child_snap = control_plane.lookup_run_snapshot(child_id)
    assert parent_snap is not None and parent_snap["state"] == "completed"
    assert child_snap is not None and child_snap["state"] == "completed"


def test_scoped_sync_state_falls_back_to_artifacts_walk_when_legacy_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / ".vibecrafted"
    monkeypatch.setenv("VIBECRAFTED_HOME", str(home))
    run_id = "legacy-270102-030303-33333"
    now_iso = _now_iso()

    legacy_meta = (
        home
        / "artifacts"
        / "org"
        / "repo"
        / "2027_0102"
        / "reports"
        / f"{run_id}.meta.json"
    )
    legacy_meta.parent.mkdir(parents=True, exist_ok=True)
    legacy_meta.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "agent": "codex",
                "skill_code": "just",
                "status": "completed",
                "exit_code": 0,
                "updated_at": now_iso,
                "root": str(tmp_path / "repo"),
            }
        ),
        encoding="utf-8",
    )

    found = control_plane.lookup_run(run_id)
    assert found is not None
    assert found["run_id"] == run_id


@pytest.mark.parametrize(
    ("bundle_id", "scheme"),
    [
        ("io.vetcoders.vibecrafted.nightly", "vibecrafted-nightly"),
        ("io.vetcoders.vibecrafted", "vibecrafted"),
    ],
)
def test_frame_open_routes_into_running_unified_vibecrafted_app(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    bundle_id: str,
    scheme: str,
) -> None:
    fake_frame = tmp_path / "vc-frame"
    monkeypatch.setattr(frame_sdk, "resolve_frame", lambda: fake_frame)
    monkeypatch.setattr(
        frame_sdk, "_running_unified_vibecrafted_app", lambda: (bundle_id, scheme)
    )
    monkeypatch.setattr(
        frame_sdk,
        "list_frame_sessions",
        lambda: {"available": True, "sessions": ["x9bus", "vc-frame"]},
    )

    open_calls: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        open_calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(frame_sdk.subprocess, "run", fake_run)
    monkeypatch.setattr(
        frame_sdk.subprocess,
        "Popen",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            AssertionError(
                "must not spawn external vc-terminal when unified app is running"
            )
        ),
    )

    rc, payload = frame_sdk.open_frame_session("x9bus")
    assert rc == 0
    assert payload["schema"] == frame_sdk.FRAME_OPEN_SCHEMA
    assert payload["ok"] is True
    assert payload["session"] == "x9bus"
    assert payload["host"] == bundle_id
    assert open_calls == [
        ["/usr/bin/open", "-b", bundle_id, f"{scheme}://frame/open?session=x9bus"]
    ]


@pytest.mark.parametrize("session_name", ["qa demo", "not-live-yet"])
def test_frame_open_falls_back_when_session_incompatible_or_not_live(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    session_name: str,
) -> None:
    fake_frame = tmp_path / "vc-frame"
    monkeypatch.setattr(frame_sdk, "resolve_frame", lambda: fake_frame)
    monkeypatch.setattr(
        frame_sdk,
        "_running_unified_vibecrafted_app",
        lambda: ("io.vetcoders.vibecrafted.nightly", "vibecrafted-nightly"),
    )
    monkeypatch.setattr(
        frame_sdk,
        "list_frame_sessions",
        lambda: {"available": True, "sessions": ["x9bus", "qa demo"]},
    )
    monkeypatch.setattr(frame_sdk, "_activate_vc_terminal_app", lambda: None)
    monkeypatch.setattr(frame_sdk, "_session_client_ids", lambda *_a, **_kw: [])
    fake_term = tmp_path / "vc-terminal"
    fake_entry = tmp_path / "vc-terminal-product-entry.sh"
    monkeypatch.setattr(frame_sdk, "resolve_terminal", lambda: fake_term)
    monkeypatch.setattr(
        frame_sdk, "_resolve_product_entry_scripts", lambda: (fake_entry, None)
    )
    spawned: list[list[str]] = []
    monkeypatch.setattr(
        frame_sdk.subprocess,
        "Popen",
        lambda argv, **_kw: spawned.append(list(argv)) or SimpleNamespace(pid=4242),
    )

    def fail_open(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        if argv and argv[0] == "/usr/bin/open":
            raise AssertionError(f"must not dispatch unified URL for {session_name!r}")
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(frame_sdk.subprocess, "run", fail_open)

    rc, payload = frame_sdk.open_frame_session(session_name)
    assert rc == 0
    assert payload["ok"] is True
    assert payload.get("host") != "io.vetcoders.vibecrafted.nightly"
    assert spawned and session_name in spawned[0]


def test_running_unified_app_requires_frame_open_capability_in_info_plist(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(frame_sdk.sys, "platform", "darwin")
    app = tmp_path / "Vibecrafted Nightly.app"
    exe = app / "Contents" / "MacOS" / "Vibecrafted Nightly"
    exe.parent.mkdir(parents=True)
    exe.write_text("", encoding="utf-8")
    plist_path = app / "Contents" / "Info.plist"

    monkeypatch.setattr(
        frame_sdk.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout=f"{exe}\n", stderr=""),
    )

    # Older bundle without VCFrameOpenURLSupported must NOT be admitted.
    plist_path.write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": "io.vetcoders.vibecrafted.nightly",
                "CFBundleURLTypes": [{"CFBundleURLSchemes": ["vibecrafted-nightly"]}],
            }
        )
    )
    assert frame_sdk._running_unified_vibecrafted_app() is None

    # Capable bundle advertising VCFrameOpenURLSupported + matching scheme IS admitted.
    plist_path.write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": "io.vetcoders.vibecrafted.nightly",
                "VCFrameOpenURLSupported": True,
                "CFBundleURLTypes": [{"CFBundleURLSchemes": ["vibecrafted-nightly"]}],
            }
        )
    )
    assert frame_sdk._running_unified_vibecrafted_app() == (
        "io.vetcoders.vibecrafted.nightly",
        "vibecrafted-nightly",
    )


def test_scoped_first_lookup_with_lock_discovers_launcher_meta_and_sees_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / ".vibecrafted"
    monkeypatch.setenv("VIBECRAFTED_HOME", str(home))
    run_id = "lockfirst-270102-060606-66666"
    root = str(tmp_path / "repo")
    started = _now_iso(-20)
    today_dir = dt.datetime.now().strftime("%Y_%m%d")

    reports_dir = home / "artifacts" / "org" / "repo" / today_dir / "reports"
    reports_dir.mkdir(parents=True)
    meta_path = reports_dir / f"{run_id}.meta.json"
    meta_path.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "agent": "codex",
                "skill_code": "just",
                "status": "running",
                "started_at": started,
                "updated_at": started,
                "root": root,
                "launcher_pid": os.getpid(),
            }
        ),
        encoding="utf-8",
    )

    lock_dir = home / "locks" / "org" / "repo"
    lock_dir.mkdir(parents=True)
    lock_file = lock_dir / f"{run_id}.lock"
    lock_file.write_text(
        f"run_id={run_id}\nagent=codex\nskill=just\nroot={root}\n"
        f"status=running\nstarted={started}\n",
        encoding="utf-8",
    )

    # First scoped lookup WITHOUT any prior full sync or snapshot.
    first = control_plane.lookup_run(run_id)
    assert first is not None and first["state"] == "running"

    # Update ONLY launcher metadata to completed (lock still present).
    completed_at = _now_iso()
    meta_path.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "agent": "codex",
                "skill_code": "just",
                "status": "completed",
                "exit_code": 0,
                "liveness": "terminal",
                "started_at": started,
                "updated_at": completed_at,
                "completed_at": completed_at,
                "root": root,
                "launcher_pid": os.getpid(),
            }
        ),
        encoding="utf-8",
    )

    second = control_plane.lookup_run(run_id)
    assert second is not None and second["state"] == "completed"
    assert second["exit_code"] == 0

    lock_file.unlink()
    third = control_plane.lookup_run(run_id)
    assert third is not None and third["state"] == "completed"
    assert third["exit_code"] == 0


@pytest.mark.parametrize("start_terminal", [False, True])
def test_scoped_first_lookup_with_lock_and_runtime_meta_discovers_launcher_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start_terminal: bool
) -> None:
    home = tmp_path / ".vibecrafted"
    monkeypatch.setenv("VIBECRAFTED_HOME", str(home))
    run_id = f"lockrt-270102-080808-{int(start_terminal):05d}"
    root = str(tmp_path / "repo")
    started = _now_iso(-20)
    today_dir = dt.datetime.now().strftime("%Y_%m%d")

    reports_dir = home / "artifacts" / "org" / "repo" / today_dir / "reports"
    reports_dir.mkdir(parents=True)
    launcher_meta = reports_dir / f"{run_id}.meta.json"
    runtime_dir = home / "control_plane" / "runtime_runs" / run_id
    runtime_dir.mkdir(parents=True)
    runtime_meta = runtime_dir / "meta.json"

    def write_both(status: str, **extra: object) -> None:
        body = json.dumps(
            {
                "run_id": run_id,
                "agent": "codex",
                "skill_code": "just",
                "status": status,
                "started_at": started,
                "updated_at": started,
                "root": root,
                "launcher_pid": os.getpid(),
                **extra,
            }
        )
        launcher_meta.write_text(body, encoding="utf-8")
        runtime_meta.write_text(body, encoding="utf-8")

    if start_terminal:
        write_both(
            "completed",
            exit_code=0,
            completed_at=started,
            liveness="terminal",
        )
    else:
        write_both("running")

    lock_dir = home / "locks" / "org" / "repo"
    lock_dir.mkdir(parents=True)
    lock_file = lock_dir / f"{run_id}.lock"
    lock_file.write_text(
        f"run_id={run_id}\nagent=codex\nskill=just\nroot={root}\n"
        f"status=running\nstarted={started}\n",
        encoding="utf-8",
    )

    first = control_plane.lookup_run(run_id)
    assert first is not None
    if start_terminal:
        assert first["state"] == "completed"
        assert first["exit_code"] == 0
    else:
        assert first["state"] == "running"
        write_both(
            "completed",
            exit_code=0,
            completed_at=_now_iso(),
            liveness="terminal",
        )
        second = control_plane.lookup_run(run_id)
        assert second is not None and second["state"] == "completed"
        assert second["exit_code"] == 0

    lock_file.unlink()
    final = control_plane.lookup_run(run_id)
    assert final is not None and final["state"] == "completed"
    assert final["exit_code"] == 0


def test_scoped_lookup_recovers_preexisting_lock_only_snapshot_without_meta_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / ".vibecrafted"
    monkeypatch.setenv("VIBECRAFTED_HOME", str(home))
    run_id = "locksnap-270102-070707-77777"
    root = str(tmp_path / "repo")
    started = _now_iso(-20)
    completed_at = _now_iso()
    today_dir = dt.datetime.now().strftime("%Y_%m%d")

    # Pre-existing running lock-only snapshot lacking a launcher meta path.
    snap_dir = home / "control_plane" / "runs"
    snap_dir.mkdir(parents=True)
    (snap_dir / f"{run_id}.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "state": "running",
                "agent": "codex",
                "skill": "justdo",
                "source": "lock",
                "started_at": started,
                "updated_at": started,
                "root": root,
                "health": "active",
            }
        ),
        encoding="utf-8",
    )

    reports_dir = home / "artifacts" / "org" / "repo" / today_dir / "reports"
    reports_dir.mkdir(parents=True)
    (reports_dir / f"{run_id}.meta.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "agent": "codex",
                "skill_code": "just",
                "status": "completed",
                "exit_code": 0,
                "liveness": "terminal",
                "started_at": started,
                "updated_at": completed_at,
                "completed_at": completed_at,
                "root": root,
                "launcher_pid": os.getpid(),
            }
        ),
        encoding="utf-8",
    )

    found = control_plane.lookup_run(run_id)
    assert found is not None and found["state"] == "completed"
    assert found["exit_code"] == 0


@pytest.mark.parametrize(
    ("toml_text", "expected"),
    [
        ('[tools.vc-frame]\nurl = "http://127.0.0.1:9000"\n', True),
        (
            '[server]\nport = 3024\n\n[tools.vc-frame]\nurl = "http://localhost:9000" # comment\n',
            True,
        ),
        ("[tools.vc-frame]\nurl='http://localhost:9000'\n", False),
        (
            '[tools.vc-frame]\nurl = "http://localhost:9000"\nextra = "unsupported"\n',
            False,
        ),
        (
            '[tools.unknown]\nurl = "http://localhost:9001"\n\n[tools.vc-frame]\nurl = "http://localhost:9000"\n',
            False,
        ),
        (
            '[tools]\nvc-frame = "http://localhost:9000"\n',
            False,
        ),
        ('[tools.vc-frame]\nurl = "https://remote.example.com"\n', False),
    ],
)
def test_stable_frame_web_origin_matches_swift_tool_destinations_parser(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    toml_text: str,
    expected: bool,
) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(toml_text, encoding="utf-8")
    monkeypatch.setattr(frame_sdk, "config_path", lambda: cfg)
    assert frame_sdk._stable_frame_web_origin_configured() is expected


@pytest.mark.parametrize("dot_session", [".", ".."])
def test_frame_open_does_not_dispatch_dot_sessions_to_unified_url(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    dot_session: str,
) -> None:
    fake_frame = tmp_path / "vc-frame"
    monkeypatch.setattr(frame_sdk, "resolve_frame", lambda: fake_frame)
    monkeypatch.setattr(
        frame_sdk,
        "_running_unified_vibecrafted_app",
        lambda: ("io.vetcoders.vibecrafted", "vibecrafted"),
    )
    monkeypatch.setattr(
        frame_sdk,
        "list_frame_sessions",
        lambda: {"available": True, "sessions": [dot_session]},
    )
    monkeypatch.setattr(frame_sdk, "_activate_vc_terminal_app", lambda: None)
    monkeypatch.setattr(frame_sdk, "_session_client_ids", lambda *_a, **_kw: [])
    fake_term = tmp_path / "vc-terminal"
    fake_entry = tmp_path / "vc-terminal-product-entry.sh"
    monkeypatch.setattr(frame_sdk, "resolve_terminal", lambda: fake_term)
    monkeypatch.setattr(
        frame_sdk, "_resolve_product_entry_scripts", lambda: (fake_entry, None)
    )
    spawned: list[list[str]] = []
    monkeypatch.setattr(
        frame_sdk.subprocess,
        "Popen",
        lambda argv, **_kw: spawned.append(list(argv)) or SimpleNamespace(pid=4242),
    )

    def fail_open(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        if argv and argv[0] == "/usr/bin/open":
            raise AssertionError(
                f"must not dispatch dot session {dot_session!r} via unified URL"
            )
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(frame_sdk.subprocess, "run", fail_open)

    rc, payload = frame_sdk.open_frame_session(dot_session)
    assert rc == 0
    assert payload["ok"] is True
    assert payload.get("host") != "io.vetcoders.vibecrafted"
    assert spawned


def test_frame_open_validates_session_name_before_listing_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_list() -> dict[str, object]:
        raise AssertionError(
            "invalid session name must fail fast before list_frame_sessions"
        )

    monkeypatch.setattr(frame_sdk, "list_frame_sessions", fail_list)
    rc, payload = frame_sdk.open_frame_session("-invalid")
    assert rc == 2
    assert payload["ok"] is False


def test_scoped_sync_discovers_launcher_meta_for_existing_snapshot_without_meta_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / ".vibecrafted"
    monkeypatch.setenv("VIBECRAFTED_HOME", str(home))
    run_id = "sealed-snap-270102-01"
    report = home / "artifacts" / f"{run_id}.md"
    report.parent.mkdir(parents=True)
    report.write_text("# Validated\n", encoding="utf-8")
    launcher_meta = home / "artifacts" / f"{run_id}.meta.json"
    launcher_meta.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "agent": "codex",
                "skill_code": "impl",
                "status": "report_validated",
                "state": "report_validated",
                "exit_code": 0,
                "liveness": "terminal",
                "report": str(report),
                "updated_at": _now_iso(-10),
            }
        ),
        encoding="utf-8",
    )
    snapshots = home / "control_plane" / "runs"
    snapshots.mkdir(parents=True)
    (snapshots / f"{run_id}.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "state": "report_validated",
            }
        ),
        encoding="utf-8",
    )

    board = control_plane.sync_state(run_id)
    projected = next(r for r in board["recent_runs"] if r["run_id"] == run_id)
    assert projected["meta"] == str(launcher_meta)
    assert projected["latest_report"] == str(report)
    assert projected["exit_code"] == 0

    def fail_meta_walk(**_kwargs):
        raise AssertionError(
            "second scoped sync must refresh persisted launcher meta without walking artifacts/"
        )

    monkeypatch.setattr(control_plane, "_iter_meta_files", fail_meta_walk)
    second = control_plane.lookup_run(run_id)
    assert second is not None and second["meta"] == str(launcher_meta)


def test_scoped_sync_replays_overlay_events_on_top_of_discovered_launcher_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / ".vibecrafted"
    monkeypatch.setenv("VIBECRAFTED_HOME", str(home))
    run_id = "overlay-evt-270102-01"
    artifact_dir = home / "artifacts" / "tests" / run_id
    artifact_dir.mkdir(parents=True)
    report = artifact_dir / "report.md"
    report.write_text("# Validated\n", encoding="utf-8")
    launcher_meta = artifact_dir / "stage.meta.json"
    launcher_meta.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "agent": "codex",
                "skill_code": "impl",
                "status": "report_validated",
                "state": "report_validated",
                "exit_code": 0,
                "liveness": "terminal",
                "root": str(tmp_path / "repo"),
                "report": str(report),
                "updated_at": "2026-07-23T12:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    # Newer-timestamp overlay event with no lifecycle `state` (like lifecycle.delivery.sealed).
    events_path = home / "control_plane" / "events.jsonl"
    events_path.parent.mkdir(parents=True, exist_ok=True)
    events_path.write_text(
        json.dumps(
            {
                "ts": _now_iso(),
                "run_id": run_id,
                "kind": "lifecycle.delivery.sealed",
                "payload": {
                    "proof_state": "passed",
                    "delivery_state": "sealed",
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    board = control_plane.sync_state(run_id)
    projected = next(r for r in board["recent_runs"] if r["run_id"] == run_id)
    assert projected["state"] == "report_validated"
    assert projected["exit_code"] == 0
    assert projected["agent"] == "codex"
    assert projected["meta"] == str(launcher_meta)

    def fail_meta_walk(**_kwargs):
        raise AssertionError(
            "subsequent scoped sync must reuse persisted launcher meta without walking artifacts/"
        )

    monkeypatch.setattr(control_plane, "_iter_meta_files", fail_meta_walk)
    second = control_plane.lookup_run(run_id)
    assert second is not None and second["state"] == "report_validated"


def test_scoped_sync_loads_event_declared_launcher_meta_without_artifacts_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / ".vibecrafted"
    monkeypatch.setenv("VIBECRAFTED_HOME", str(home))
    run_id = "evtmeta-270102-01"
    artifact_dir = home / "artifacts" / "org" / "repo" / "2027_0102" / "reports"
    artifact_dir.mkdir(parents=True)
    launcher_meta = artifact_dir / f"{run_id}.meta.json"
    launcher_meta.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "agent": "codex",
                "skill_code": "just",
                "status": "completed",
                "exit_code": 0,
                "liveness": "terminal",
                "root": str(tmp_path / "repo"),
                "updated_at": _now_iso(),
            }
        ),
        encoding="utf-8",
    )
    events_path = home / "control_plane" / "events.jsonl"
    events_path.parent.mkdir(parents=True, exist_ok=True)
    events_path.write_text(
        json.dumps(
            {
                "ts": _now_iso(-10),
                "run_id": run_id,
                "kind": "launch",
                "payload": {
                    "agent": "codex",
                    "skill": "justdo",
                    "root": str(tmp_path / "repo"),
                    "meta": str(launcher_meta),
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    def fail_meta_walk(**_kwargs):
        raise AssertionError(
            "event-declared launcher meta path must be read directly without walking artifacts/"
        )

    monkeypatch.setattr(control_plane, "_iter_meta_files", fail_meta_walk)
    found = control_plane.lookup_run(run_id)
    assert found is not None
    assert found["state"] == "completed"
    assert found["exit_code"] == 0
    assert found["meta"] == str(launcher_meta)


@pytest.mark.parametrize("with_stale_lock", [False, True])
def test_scoped_sync_recovers_relocated_launcher_meta_when_snapshot_path_is_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_stale_lock: bool
) -> None:
    home = tmp_path / ".vibecrafted"
    monkeypatch.setenv("VIBECRAFTED_HOME", str(home))
    run_id = "reloc-270102-01"
    started = _now_iso(-60)
    old_meta = (
        home / "artifacts" / "org" / "old-dir" / "2027_0102" / f"{run_id}.meta.json"
    )
    new_meta = (
        home / "artifacts" / "org" / "new-dir" / "2027_0102" / f"{run_id}.meta.json"
    )
    new_meta.parent.mkdir(parents=True)
    new_meta.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "agent": "codex",
                "skill_code": "just",
                "status": "completed",
                "exit_code": 0,
                "liveness": "terminal",
                "started_at": started,
                "updated_at": _now_iso(),
                "completed_at": _now_iso(),
                "root": str(tmp_path / "repo"),
            }
        ),
        encoding="utf-8",
    )
    snapshots = home / "control_plane" / "runs"
    snapshots.mkdir(parents=True)
    (snapshots / f"{run_id}.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "state": "running",
                "status": "running",
                "source": "lock" if with_stale_lock else "agent-meta",
                "started_at": started,
                "meta": str(old_meta),
            }
        ),
        encoding="utf-8",
    )
    if with_stale_lock:
        lock_dir = home / "locks" / "org" / "repo"
        lock_dir.mkdir(parents=True)
        (lock_dir / f"{run_id}.lock").write_text(
            f"run_id={run_id}\nagent=codex\nskill=just\nroot={tmp_path / 'repo'}\n"
            f"status=running\nstarted={started}\n",
            encoding="utf-8",
        )

    first = control_plane.lookup_run(run_id)
    assert first is not None
    assert first["state"] == "completed"
    assert first["exit_code"] == 0
    assert first["meta"] == str(new_meta)

    def fail_meta_walk(**_kwargs):
        raise AssertionError(
            "second scoped poll after relocation recovery must not walk artifacts/"
        )

    monkeypatch.setattr(control_plane, "_iter_meta_files", fail_meta_walk)
    second = control_plane.lookup_run(run_id)
    assert second is not None
    assert second["state"] == "completed"
    assert second["exit_code"] == 0
    assert second["meta"] == str(new_meta)


def test_scoped_sync_loads_event_meta_directly_when_snapshot_meta_path_is_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / ".vibecrafted"
    monkeypatch.setenv("VIBECRAFTED_HOME", str(home))
    run_id = "reloc-evt-270102-01"
    old_meta = (
        home / "artifacts" / "org" / "old-dir" / "2027_0102" / f"{run_id}.meta.json"
    )
    new_meta = (
        home / "artifacts" / "org" / "new-dir" / "2027_0102" / f"{run_id}.meta.json"
    )
    new_meta.parent.mkdir(parents=True)
    new_meta.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "agent": "codex",
                "skill_code": "just",
                "status": "completed",
                "exit_code": 0,
                "liveness": "terminal",
                "root": str(tmp_path / "repo"),
                "updated_at": _now_iso(),
            }
        ),
        encoding="utf-8",
    )
    snapshots = home / "control_plane" / "runs"
    snapshots.mkdir(parents=True)
    (snapshots / f"{run_id}.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "state": "running",
                "meta": str(old_meta),
            }
        ),
        encoding="utf-8",
    )
    events_path = home / "control_plane" / "events.jsonl"
    events_path.parent.mkdir(parents=True, exist_ok=True)
    events_path.write_text(
        json.dumps(
            {
                "ts": _now_iso(-10),
                "run_id": run_id,
                "kind": "launch",
                "payload": {
                    "agent": "codex",
                    "skill": "justdo",
                    "root": str(tmp_path / "repo"),
                    "meta": str(new_meta),
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    def fail_meta_walk(**_kwargs):
        raise AssertionError(
            "event-declared relocated launcher meta must load directly without walking artifacts/"
        )

    monkeypatch.setattr(control_plane, "_iter_meta_files", fail_meta_walk)
    found = control_plane.lookup_run(run_id)
    assert found is not None
    assert found["state"] == "completed"
    assert found["exit_code"] == 0
    assert found["meta"] == str(new_meta)
