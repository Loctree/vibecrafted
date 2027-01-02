"""Contract & regression tests for control-plane sync perf and unified frame open.

Covers:
1. Unchanged settled snapshots keep ``settlement["revision"]`` and skip redundant
   ``_write_run_snapshot`` / ``persist_settlement_to_meta`` fsync rewrites.
2. ``collect_lifecycle_activity()`` skips storage maintenance and legacy
   ``artifacts/`` walks while returning accurate active/stalled lanes.
3. Scoped ``sync_state(only_run_id=...)`` skips the ``artifacts/`` walk when the
   target run is already present in snapshots/runtime_runs/events, while still
   falling back to ``_iter_meta_files()`` for legacy artifact-only runs.
4. ``frame_sdk.open_frame_session()`` routes straight into a running unified
   Vibecrafted Nightly / Stable app via its URL scheme before falling back to
   external ``vc-terminal``.

𝚅𝚒𝚋𝚎𝚌𝚛𝚊𝚏𝚝𝚎𝚍. with AI Agents by Vetcoders (c)2024-2026 LibraxisAI
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from vibecrafted_core import control_plane, frame_sdk, run_board


def _seed_settled_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_id: str = "just-270102-010101-11111",
) -> tuple[Path, Path]:
    home = tmp_path / ".vibecrafted"
    monkeypatch.setenv("VIBECRAFTED_HOME", str(home))
    now_iso = dt.datetime.now(tz=dt.UTC).isoformat()

    runtime_dir = home / "control_plane" / "runtime_runs" / run_id
    runtime_dir.mkdir(parents=True, exist_ok=True)
    runtime_meta = runtime_dir / "meta.json"
    runtime_meta.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "agent": "codex",
                "skill": "justdo",
                "status": "completed",
                "state": "completed",
                "exit_code": 0,
                "started_at": now_iso,
                "updated_at": now_iso,
                "completed_at": now_iso,
                "root": str(tmp_path / "repo"),
                "settlement_revision": 1,
            }
        ),
        encoding="utf-8",
    )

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
    home, _ = _seed_settled_snapshot(tmp_path, monkeypatch)
    run_id = "just-270102-010101-11111"

    # First pass materializes snapshot + revision.
    control_plane.sync_state(include_orphans=False)
    snap_path = home / "control_plane" / "runs" / f"{run_id}.json"
    first_snap = json.loads(snap_path.read_text(encoding="utf-8"))
    assert first_snap.get("settlement", {}).get("revision") == first_snap.get(
        "settlement_revision"
    )

    # Second pass with identical inputs must NOT rewrite the snapshot or runtime meta.
    writes: list[str] = []
    real_write = control_plane._write_run_snapshot

    def spy_write(path: Path, previous, payload):
        writes.append(path.stem)
        return real_write(path, previous, payload)

    monkeypatch.setattr(control_plane, "_write_run_snapshot", spy_write)
    control_plane.sync_state(include_orphans=False)

    assert writes == [], f"Expected zero redundant snapshot rewrites, got: {writes}"


def test_collect_lifecycle_activity_skips_maintenance_and_launcher_meta_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / ".vibecrafted"
    monkeypatch.setenv("VIBECRAFTED_HOME", str(home))
    runs_dir = home / "control_plane" / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    now_iso = dt.datetime.now(tz=dt.UTC).isoformat()

    (runs_dir / "act-1.json").write_text(
        json.dumps(
            {
                "run_id": "act-1",
                "state": "running",
                "health": "active",
                "started_at": now_iso,
                "updated_at": now_iso,
                "root": str(tmp_path / "repo"),
            }
        ),
        encoding="utf-8",
    )
    (runs_dir / "stl-1.json").write_text(
        json.dumps(
            {
                "run_id": "stl-1",
                "state": "stalled",
                "health": "stalled",
                "started_at": now_iso,
                "updated_at": now_iso,
                "root": str(tmp_path / "repo"),
            }
        ),
        encoding="utf-8",
    )

    def fail_maintenance():
        raise AssertionError(
            "collect_lifecycle_activity must not run storage maintenance"
        )

    def fail_meta_walk():
        raise AssertionError("collect_lifecycle_activity must not walk artifacts/")

    monkeypatch.setattr(
        control_plane, "_maintain_runtime_run_storage", fail_maintenance
    )
    monkeypatch.setattr(control_plane, "_iter_meta_files", fail_meta_walk)

    result = run_board.collect_lifecycle_activity()
    assert result["summary"] == {"lanes": 2, "running": 1, "worktrees": 0}
    assert {lane["run_id"] for lane in result["lanes"]} == {"act-1", "stl-1"}


def test_scoped_sync_state_skips_artifacts_walk_when_run_already_known(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_settled_snapshot(tmp_path, monkeypatch, run_id="just-270102-020202-22222")
    run_id = "just-270102-020202-22222"

    def fail_meta_walk():
        raise AssertionError(
            "scoped sync_state must not walk artifacts/ when target run is already resolved"
        )

    monkeypatch.setattr(control_plane, "_iter_meta_files", fail_meta_walk)

    found = control_plane.lookup_run(run_id)
    assert found is not None
    assert found["run_id"] == run_id


def test_scoped_sync_state_falls_back_to_artifacts_walk_when_legacy_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / ".vibecrafted"
    monkeypatch.setenv("VIBECRAFTED_HOME", str(home))
    run_id = "legacy-270102-030303-33333"
    now_iso = dt.datetime.now(tz=dt.UTC).isoformat()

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
