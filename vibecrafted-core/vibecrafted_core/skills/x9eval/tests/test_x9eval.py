"""Tests for the restored classic pre-27.11 9-model x9eval launcher and HTML grading shim."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

SKILL = Path(__file__).resolve().parents[1]


@pytest.fixture
def classic_wave(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for var in (
        "C",
        "O",
        "G",
        "C1",
        "C2",
        "C3",
        "O1",
        "O2",
        "O3",
        "G1",
        "G2",
        "G3",
        "FLEETS",
        "SKILL",
        "REPO",
        "BASE_SHA",
        "PLAN_DIR",
        "WORKTREE",
        "SLEEP_SEC",
        "RETRIES",
        "RETRY_SLEEP_SEC",
        "MANIFEST_PATH",
    ):
        monkeypatch.delenv(var, raising=False)
    calls = tmp_path / "calls.jsonl"
    manifest = tmp_path / "wave.json"
    stub = tmp_path / "runner"
    stub.write_text(
        "#!"
        + sys.executable
        + "\n"
        + """
import json
import os
import sys
from pathlib import Path

calls = Path(os.environ["X9EVAL_CLASSIC_CALLS"])
prior = calls.read_text().splitlines() if calls.exists() else []
ordinal = len(prior) + 1
with calls.open("a") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:]}) + "\\n")
if ordinal == int(os.environ.get("X9EVAL_CLASSIC_FAIL_AT", "0")):
    print("transient contention", file=sys.stderr)
    sys.exit(7)
print(json.dumps({
    "run_id": f"work-261128-120000-{ordinal:05d}",
    "worktree_path": f"/wt/{ordinal}",
    "report": f"/rep/{ordinal}.md",
    "transcript": f"/tr/{ordinal}.log",
}))
""",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    monkeypatch.setenv("X9_RUNNER", str(stub))
    monkeypatch.setenv("X9EVAL_CLASSIC_CALLS", str(calls))
    state_dir = tmp_path / "vc-state"
    state_dir.mkdir()
    monkeypatch.setenv("VIBECRAFTED_HOME", str(state_dir))
    monkeypatch.setenv("X9EVAL_HOME", str(state_dir))
    monkeypatch.setenv("X9RUN_HOME", str(state_dir))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("X9RUN_TELEMETRY_FILE", raising=False)
    monkeypatch.delenv("X9EVAL_TELEMETRY_FILE", raising=False)

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(SKILL / "scripts/x9eval"),
                *args,
                "--sleep",
                "0",
                "--retry-sleep",
                "0",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    return run, calls, manifest


def test_classic_default_launches_nine_models_in_dry_run(classic_wave) -> None:
    run, calls, manifest = classic_wave
    res = run("--prompt", "audit contract", "--dry-run", "--manifest", str(manifest))
    assert res.returncode == 0, res.stderr
    assert res.stdout.count("[dry-run]") == 9
    assert not calls.exists()
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert payload["schema"] == "x9eval.wave-manifest.v1"
    assert payload["dry_run"] is True
    assert payload["finalized"] is True
    assert [r["agent"] for r in payload["runs"]] == (
        ["claude"] * 3 + ["codex"] * 3 + ["agy"] * 3
    )
    assert [r["model"] for r in payload["runs"]] == [
        "claude-opus-5-6",
        "claude-sonnet-5-6",
        "claude-haiku-5-5",
        "gpt-6.2-sol",
        "gpt-6.1-terra",
        "gpt-6.3-astra",
        "gemini-4-neon-high",
        "gemini-4-carbon-high",
        "gemini-helium-xhigh",
    ]
    assert all(not r["model"].startswith("gemini-4-helium-") for r in payload["runs"])


def test_classic_only_and_model_override_flags_work(classic_wave) -> None:
    run, calls, manifest = classic_wave
    res = run(
        "--only",
        "claude,codex",
        "--c1",
        "claude-custom-1",
        "--o2",
        "gpt-custom-2",
        "--prompt",
        "check",
        "--no-embargo",
        "--manifest",
        str(manifest),
        "--runtime",
        "headless",
    )
    assert res.returncode == 0, res.stderr
    entries = [json.loads(line) for line in calls.read_text().splitlines()]
    assert len(entries) == 6
    assert entries[0]["argv"][:5] == [
        "workflow",
        "claude",
        "--model",
        "claude-custom-1",
        "--repo",
    ]
    assert entries[4]["argv"][:5] == [
        "workflow",
        "codex",
        "--model",
        "gpt-custom-2",
        "--repo",
    ]
    assert "--runtime" in entries[0]["argv"]
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert payload["embargo"] is False
    assert payload["finalized"] is True
    assert payload["runs"][0]["run_id"] == "work-261128-120000-00001"


def test_classic_claude_only_and_retry_on_contention(
    classic_wave, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, calls, manifest = classic_wave
    monkeypatch.setenv("X9EVAL_CLASSIC_FAIL_AT", "1")
    res = run(
        "--claude-only",
        "-p",
        "verify",
        "--retries",
        "2",
        "--manifest",
        str(manifest),
    )
    assert res.returncode == 0, res.stderr
    entries = [json.loads(line) for line in calls.read_text().splitlines()]
    assert len(entries) == 4  # slot 1 failed once, retried, then slots 2 & 3
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert len(payload["runs"]) == 3
    assert payload["finalized"] is True


def test_x9eval_atlas_shim_renders_offline_grading_sheet(tmp_path: Path) -> None:
    html_out = tmp_path / "grading.html"
    md_out = tmp_path / "grading.md"
    res = subprocess.run(
        [
            sys.executable,
            str(SKILL / "scripts/atlas_gen.py"),
            "render-eval",
            "--input",
            str(SKILL / "examples/sample-eval.json"),
            "--output",
            str(html_out),
            "--markdown",
            str(md_out),
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    receipt = json.loads(res.stdout)
    assert receipt["ok"] is True
    assert receipt["validation"]["ok"] is True
    assert html_out.is_file()
    assert md_out.is_file()


def test_classic_telemetry_block_auto_reroute_and_route_subcommand(
    classic_wave, tmp_path: Path
) -> None:
    run, calls, manifest = classic_wave
    snap = tmp_path / "telemetry.json"
    snap.write_text(
        json.dumps(
            {
                "models": {
                    "claude:fable": {
                        "remaining_ratio": 0.0,
                        "stale": False,
                        "window_id": "anthropic:7d:fable",
                    }
                },
                "providers": {
                    "claude": {
                        "remaining_ratio": 0.92,
                        "stale": False,
                        "window_id": "anthropic:7d",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    blocked = run(
        "--claude-only",
        "--c3",
        "claude-fable-5-2",
        "--telemetry-snapshot",
        str(snap),
        "-p",
        "check",
    )
    assert blocked.returncode == 2
    assert "Telemetry policy blocked slot(s)" in blocked.stderr
    assert not calls.exists()

    rerouted = run(
        "--claude-only",
        "--c3",
        "claude-fable-5-2",
        "--telemetry-snapshot",
        str(snap),
        "--auto-reroute",
        "-p",
        "check",
        "--manifest",
        str(manifest),
    )
    assert rerouted.returncode == 0, rerouted.stderr
    entries = [json.loads(line) for line in calls.read_text().splitlines()]
    assert len(entries) == 3
    assert all("claude-fable-5-2" not in e["argv"] for e in entries)

    route_cp = subprocess.run(
        [
            sys.executable,
            str(SKILL / "scripts/x9eval"),
            "route",
            "x9",
            "--state-home",
            str(tmp_path / "vc-state"),
            "--telemetry-snapshot",
            str(snap),
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert route_cp.returncode == 0, route_cp.stderr
    route_payload = json.loads(route_cp.stdout)
    assert route_payload["schema"] == "vibecrafted.model-routing.v1"
    assert len(route_payload["slots"]) == 9


def test_classic_invalid_agy_gemini_4_helium_typo_fails_before_launch(
    classic_wave,
) -> None:
    run, calls, manifest = classic_wave
    res = run(
        "--agy-only",
        "--g3",
        "gemini-4-helium-xhigh",
        "-p",
        "check",
        "--manifest",
        str(manifest),
    )
    assert res.returncode == 2
    assert "gemini-helium-xhigh" in res.stderr
    assert "without '-4-'" in res.stderr
    assert not calls.exists()
    assert not manifest.exists()
