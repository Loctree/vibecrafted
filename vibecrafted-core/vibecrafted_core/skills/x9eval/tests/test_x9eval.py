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
