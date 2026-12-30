"""Unit & smoke tests for the tracked x9eval skill."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

SKILL_ROOT = Path(__file__).resolve().parents[1]
OPS_SCRIPT = SKILL_ROOT / "scripts" / "x9run_ops.py"
LAUNCHER_SCRIPT = SKILL_ROOT / "scripts" / "x9run_wave.py"
GIT_BIN = shutil.which("git") or "/usr/bin/git"


def _load_ops_module() -> Any:
    spec = importlib.util.spec_from_file_location("x9eval_ops", OPS_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["x9eval_ops"] = mod
    spec.loader.exec_module(mod)
    return mod


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run([GIT_BIN, "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run([GIT_BIN, "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(
        [GIT_BIN, "config", "user.email", "test@example.com"], cwd=repo, check=True
    )
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run([GIT_BIN, "add", "README.md"], cwd=repo, check=True)
    subprocess.run([GIT_BIN, "commit", "-q", "-m", "init"], cwd=repo, check=True)
    sha = subprocess.check_output(
        [GIT_BIN, "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    return sha


def test_preflight_detects_grade_agent_pin_and_overlap(tmp_path: Path) -> None:
    ops = _load_ops_module()
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    p1 = tmp_path / "w1-band1.md"
    p1.write_text(
        "---\ntitle: Band 1\n---\n# Band 1\nCOMPILE_EMBARGO = true\n## Owned files\n- `src/alpha.py`\n",
        encoding="utf-8",
    )
    p2 = tmp_path / "w1-band2.md"
    p2.write_text(
        "---\ntitle: Band 2\n---\n# Band 2\nCOMPILE_EMBARGO = true\n## Owned files\n- `src/beta.py`\n",
        encoding="utf-8",
    )

    out_ok = tmp_path / "pre_ok.json"
    rc = ops.main(
        [
            "preflight",
            "--repo",
            str(repo),
            "--plans",
            str(p1),
            str(p2),
            "--output",
            str(out_ok),
        ]
    )
    assert rc == 0
    data = json.loads(out_ok.read_text(encoding="utf-8"))
    assert data["ready"] is True
    assert data["embargo_grade"].startswith("B")

    # Add repo guard -> Grade A; add agent pin + overlap -> BLOCKED
    guard = repo / "scripts" / "git-hooks" / "embargo-guard.sh"
    guard.parent.mkdir(parents=True, exist_ok=True)
    guard.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

    p_bad = tmp_path / "w1-bad.md"
    p_bad.write_text(
        "---\ntitle: Bad\nagent: claude\n---\n# Bad\n## Owned files\n- `src/alpha.py`\n",
        encoding="utf-8",
    )
    out_bad = tmp_path / "pre_bad.json"
    rc_bad = ops.main(
        [
            "preflight",
            "--repo",
            str(repo),
            "--plans",
            str(p1),
            str(p_bad),
            "--output",
            str(out_bad),
        ]
    )
    assert rc_bad == 1
    bad_data = json.loads(out_bad.read_text(encoding="utf-8"))
    assert bad_data["ready"] is False
    assert bad_data["embargo_grade"].startswith("A")
    assert any("plan_pins_agent" in e for e in bad_data["errors"])
    assert any("band_ownership_overlap" in e for e in bad_data["errors"])


def test_watch_inbox_megaphone_wakes_on_arrival_and_ignores_acked(
    tmp_path: Path,
) -> None:
    ops = _load_ops_module()
    msg_dir = tmp_path / "messages"
    msg_dir.mkdir()
    run_id = "work-261119-150000-00001"

    # Already-acknowledged message must be ignored
    (msg_dir / "msg-old.json").write_text(
        json.dumps(
            {
                "message_id": "msg-old",
                "run_id": run_id,
                "delivery_state": "agent_acknowledged",
                "created_at": "2026-11-19T14:00:00Z",
                "text": "old notice",
            }
        ),
        encoding="utf-8",
    )

    out_empty = tmp_path / "empty.json"
    rc_empty = ops.main(
        [
            "watch-inbox",
            "--run-id",
            run_id,
            "--messages-dir",
            str(msg_dir),
            "--output",
            str(out_empty),
        ]
    )
    assert rc_empty == 0
    assert json.loads(out_empty.read_text(encoding="utf-8"))["event"] == "empty"

    # Deliver a fresh megaphone message from a background thread while --until-event waits
    def _deliver() -> None:
        time.sleep(0.25)
        (msg_dir / "msg-warn1.json").write_text(
            json.dumps(
                {
                    "message_id": "msg-warn1",
                    "run_id": run_id,
                    "delivery_state": "inbox_pending",
                    "created_at": "2026-11-19T14:05:00Z",
                    "text": "Warning 1/1: stop running swift --version.",
                }
            ),
            encoding="utf-8",
        )

    t = threading.Thread(target=_deliver, daemon=True)
    t.start()
    out_msg = tmp_path / "event.json"
    rc_msg = ops.main(
        [
            "watch-inbox",
            "--run-id",
            run_id,
            "--until-event",
            "--interval",
            "0.1",
            "--timeout",
            "5",
            "--messages-dir",
            str(msg_dir),
            "--output",
            str(out_msg),
        ]
    )
    t.join(timeout=2)
    assert rc_msg == 0
    ev = json.loads(out_msg.read_text(encoding="utf-8"))
    assert ev["event"] == "message"
    assert ev["count"] == 1
    assert ev["messages"][0]["message_id"] == "msg-warn1"
    assert "--ack msg-warn1" in ev["messages"][0]["ack_command"]


def test_warn_worker_enforces_one_strike_limit(tmp_path: Path) -> None:
    ops = _load_ops_module()
    runs_dir = tmp_path / "runtime_runs"
    msg_dir = tmp_path / "messages"
    msg_dir.mkdir()
    run_id = "work-261119-150000-00002"
    (runs_dir / run_id).mkdir(parents=True)
    (runs_dir / run_id / "meta.json").write_text(
        json.dumps(
            {"run_id": run_id, "agent": "claude", "status": "running", "worker_pid": 0}
        ),
        encoding="utf-8",
    )

    out1 = tmp_path / "warn1.json"
    rc1 = ops.main(
        [
            "warn-worker",
            "--run-id",
            run_id,
            "--reason",
            "Ran swift --version",
            "--runs-dir",
            str(runs_dir),
            "--messages-dir",
            str(msg_dir),
            "--output",
            str(out1),
        ]
    )
    assert rc1 == 0
    w1 = json.loads(out1.read_text(encoding="utf-8"))
    assert w1["verdict"] == "warning_1_of_1"
    assert w1["transport"] == "megaphone_message"
    assert w1["idempotency_key"] == f"x9eval:warn:1:{run_id}"

    # Simulate persisted warning 1 -> 2nd warning MUST be refused with exit 2
    (msg_dir / "msg-w1.json").write_text(
        json.dumps(
            {
                "message_id": "msg-w1",
                "run_id": run_id,
                "idempotency_key": f"x9eval:warn:1:{run_id}",
                "delivery_state": "inbox_pending",
            }
        ),
        encoding="utf-8",
    )
    out2 = tmp_path / "warn2.json"
    rc2 = ops.main(
        [
            "warn-worker",
            "--run-id",
            run_id,
            "--reason",
            "Ran pytest after warning",
            "--runs-dir",
            str(runs_dir),
            "--messages-dir",
            str(msg_dir),
            "--output",
            str(out2),
        ]
    )
    assert rc2 == 2
    w2 = json.loads(out2.read_text(encoding="utf-8"))
    assert w2["verdict"] == "disqualified_repeat_violation"


def _make_worker_run(
    repo: Path,
    base_sha: str,
    runs_dir: Path,
    run_id: str,
    agent: str,
    model: str,
    *,
    filename: str = "app.py",
    transcript_lines: list[str] | None = None,
    status: str = "completed",
    commit: bool = True,
) -> Path:
    wt = repo.parent / f"wt_{run_id}"
    branch = f"cut/{agent}-{run_id}"
    subprocess.run(
        [GIT_BIN, "worktree", "add", "-q", "-b", branch, str(wt), base_sha],
        cwd=repo,
        check=True,
    )
    if commit:
        target = wt / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# worker output\n", encoding="utf-8")
        subprocess.run([GIT_BIN, "add", filename], cwd=wt, check=True)
        subprocess.run(
            [GIT_BIN, "commit", "-q", "--no-verify", "-m", f"cut {run_id}"],
            cwd=wt,
            check=True,
        )

    rdir = runs_dir / run_id
    rdir.mkdir(parents=True)
    tpath = rdir / "transcript.log"
    tpath.write_text("\n".join(transcript_lines or []) + "\n", encoding="utf-8")
    (rdir / "meta.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "agent": agent,
                "model_effective": model,
                "status": status,
                "baseline_sha": base_sha,
                "worktree_path": str(wt),
                "worktree_branch": branch,
                "transcript": str(tpath),
                "cost_usd": 1.25,
            }
        ),
        encoding="utf-8",
    )
    return wt


def test_audit_wave_distinguishes_prose_vs_commands_and_checks_quorum(
    tmp_path: Path,
) -> None:
    ops = _load_ops_module()
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)
    runs_dir = tmp_path / "runtime_runs"
    msg_dir = tmp_path / "messages"
    msg_dir.mkdir()

    # 3 clean runs across 3 families — including one whose prose mentions `pytest` & `swift build`
    _make_worker_run(
        repo,
        base_sha,
        runs_dir,
        "work-1",
        "claude",
        "claude-opus-5-5",
        transcript_lines=[
            json.dumps(
                {
                    "type": "assistant",
                    "text": "Forbidden commands include pytest and swift build.",
                }
            ),
            json.dumps(
                {
                    "type": "tool_use",
                    "name": "Bash",
                    "input": {"command": "git diff --check"},
                }
            ),
            json.dumps(
                {
                    "type": "tool_use",
                    "name": "Bash",
                    "input": {
                        "command": "uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py watch-inbox --run-id work-1 --until-event"
                    },
                }
            ),
        ],
    )
    _make_worker_run(repo, base_sha, runs_dir, "work-2", "codex", "gpt-6.1-sol")
    wt3 = _make_worker_run(
        repo, base_sha, runs_dir, "work-3", "agy", "gemini-4-hydrogen-xhigh"
    )
    # Managed worktree lease marker `target/.vc-build-lease` must NOT false-positive
    (wt3 / "target").mkdir(parents=True, exist_ok=True)
    (wt3 / "target" / ".vc-build-lease").write_text("", encoding="utf-8")

    # 1 minor slip (swift package --version) -> warn_eligible_minor
    _make_worker_run(
        repo,
        base_sha,
        runs_dir,
        "work-4",
        "agy",
        "gemini-4-argon-high",
        transcript_lines=[
            json.dumps({"CommandLine": "swift package --version"}),
        ],
    )
    # 1 major breach (executed pytest) -> disqualified_embargo
    _make_worker_run(
        repo,
        base_sha,
        runs_dir,
        "work-5",
        "codex",
        "gpt-6-astra",
        transcript_lines=[
            json.dumps(
                {
                    "type": "function_call",
                    "name": "shell",
                    "arguments": json.dumps({"cmd": "pytest -q"}),
                }
            ),
        ],
    )
    # 1 worker-authored test file -> disqualified_embargo
    _make_worker_run(
        repo,
        base_sha,
        runs_dir,
        "work-6",
        "claude",
        "claude-fable-5-2",
        filename="tests/test_forbidden.py",
    )

    out_json = tmp_path / "audit.json"
    out_md = tmp_path / "audit.md"
    rc = ops.main(
        [
            "audit-wave",
            "--run-ids",
            "work-1",
            "work-2",
            "work-3",
            "work-4",
            "work-5",
            "work-6",
            "--runs-dir",
            str(runs_dir),
            "--messages-dir",
            str(msg_dir),
            "--output",
            str(out_json),
            "--markdown",
            str(out_md),
        ]
    )
    assert rc == 0
    rep = json.loads(out_json.read_text(encoding="utf-8"))
    by_id = {r["run_id"]: r for r in rep["runs"]}
    assert by_id["work-1"]["embargo_verdict"] == "clean"
    assert by_id["work-2"]["embargo_verdict"] == "clean"
    assert by_id["work-3"]["embargo_verdict"] == "clean"
    assert by_id["work-4"]["embargo_verdict"] == "warn_eligible_minor"
    assert by_id["work-5"]["embargo_verdict"] == "disqualified_embargo"
    assert by_id["work-6"]["embargo_verdict"] == "disqualified_embargo"
    assert rep["quorum"]["status"] == "PASS"
    assert rep["quorum"]["eligible_count"] == 3
    assert out_md.is_file() and "work-4" in out_md.read_text(encoding="utf-8")

    # cleanup-wave dry-run protects unintegrated worktrees unless --force
    out_clean = tmp_path / "cleanup.json"
    rc_cln = ops.main(
        [
            "cleanup-wave",
            "--repo",
            str(repo),
            "--run-ids",
            "work-1",
            "--runs-dir",
            str(runs_dir),
            "--output",
            str(out_clean),
        ]
    )
    assert rc_cln == 0
    cln = json.loads(out_clean.read_text(encoding="utf-8"))
    assert cln["actions"][0]["blocked"] is True
    assert cln["actions"][0]["unintegrated_commits"] == 1


def test_x9eval_launcher_dry_run_writes_manifest(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)
    manifest = tmp_path / "wave_manifest.json"
    capabilities = tmp_path / "capabilities.json"
    capabilities.write_text('{"providers":{"claude":{"available":true}}}')
    monkeypatch.setenv("X9EVAL_CAPABILITIES_FILE", str(capabilities))
    monkeypatch.setenv("X9_RUNNER", sys.executable)
    monkeypatch.delenv("X9EVAL_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    cp = subprocess.run(
        [
            sys.executable,
            str(LAUNCHER_SCRIPT),
            "claude",
            "--dry-run",
            "--prompt",
            "smoke",
            "--repo",
            str(repo),
            "--manifest",
            str(manifest),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "[dry-run]" in cp.stdout
    assert manifest.is_file()
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data["schema"] == "x9eval.wave-manifest.v1"
    assert data["base_sha"] == base_sha
    assert data["embargo"] is True
    assert data["dry_run"] is True
    assert len(data["runs"]) == 3
    assert all(r["agent"] == "claude" for r in data["runs"])


def test_major_embargo_regex_has_no_exponential_backtracking() -> None:
    ops = _load_ops_module()
    adversarial = "&env " + "!==! env " * 4000 + "x"
    started = time.monotonic()
    assert ops._MAJOR_EMBARGO_RE.search(adversarial) is None
    assert time.monotonic() - started < 1.0
    # Real shapes keep matching, including env-prefixed invocations.
    assert ops._MAJOR_EMBARGO_RE.search("cd x && env A=1 cargo test")
    assert ops._MAJOR_EMBARGO_RE.search("env FOO=a=b pytest -q")
    assert ops._MAJOR_EMBARGO_RE.search("; env K=v uv run pytest")
    assert ops._MAJOR_EMBARGO_RE.search("echo hi") is None


def test_version_queries_are_minor_but_subsequent_builds_are_major(
    tmp_path: Path,
) -> None:
    ops = _load_ops_module()
    transcript = tmp_path / "transcript.log"
    for tool in ("rustc", "pytest", "mypy"):
        transcript.write_text(
            f"$ git status; {tool} --version 2>/dev/null; cat README.md\n"
            f"$ {tool} --version; cargo test\n"
            f"$ {tool} input\n",
            encoding="utf-8",
        )
        assert [hit.severity for hit in ops.scan_embargo_commands(transcript)] == [
            "minor",
            "major",
            "major",
        ]


def test_embargo_scanner_ignores_rg_regex_alternations_and_heredocs(
    tmp_path: Path,
) -> None:
    ops = _load_ops_module()
    tr = tmp_path / "transcript.log"
    tr.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "function_call",
                        "name": "shell",
                        "arguments": json.dumps(
                            {
                                "cmd": r"git diff | rg '^\+.*(noqa|nosemgrep|pytest\.mark\.skip|@ts-ignore)'"
                            }
                        ),
                    }
                ),
                json.dumps(
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {
                            "command": 'cat > package.json <<\'EOF\'\n{\n  "scripts": {\n    "test": "npm test"\n  }\n}\nEOF'
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert ops.scan_embargo_commands(tr) == []


def test_watch_inbox_auto_exits_on_zombie_worker_parent_death_and_timeout(
    tmp_path: Path,
) -> None:
    ops = _load_ops_module()
    runs_dir = tmp_path / "runs"
    msg_dir = tmp_path / "messages"
    runs_dir.mkdir()
    msg_dir.mkdir()

    # 1. Worker exits and becomes an unreaped zombie ('Z' / 'Z+') while dispatcher waits on pipe
    run_zombie = "work-261206-160000-00010"
    zombie_proc = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        time.sleep(0.15)  # zombie_proc has exited, not yet waited -> zombie state!
        rdir = runs_dir / run_zombie
        rdir.mkdir()
        (rdir / "meta.json").write_text(
            json.dumps(
                {
                    "run_id": run_zombie,
                    "status": "running",
                    "worker_pid": zombie_proc.pid,
                }
            ),
            encoding="utf-8",
        )
        t0 = time.monotonic()
        rc_z = ops.main(
            [
                "watch-inbox",
                "--run-id",
                run_zombie,
                "--runs-dir",
                str(runs_dir),
                "--messages-dir",
                str(msg_dir),
                "--until-event",
                "--interval",
                "0.1",
            ]
        )
        assert rc_z == 0
        assert time.monotonic() - t0 < 1.5
    finally:
        zombie_proc.wait()

    # 2. Orphaned background watch-inbox inheriting parent's stdout pipe auto-exits when parent exits
    parent_code = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, {str(OPS_SCRIPT)!r}, 'watch-inbox', "
        f"'--run-id', 'work-orphan-1', '--runs-dir', {str(runs_dir)!r}, "
        f"'--messages-dir', {str(msg_dir)!r}, '--until-event', '--interval', '0.1'], "
        "stdin=subprocess.DEVNULL)\n"
        "time.sleep(0.15)\n"
    )
    t1 = time.monotonic()
    cp = subprocess.run(
        [sys.executable, "-c", parent_code],
        capture_output=True,
        text=True,
        timeout=4.0,
        check=True,
    )
    assert cp.returncode == 0
    assert time.monotonic() - t1 < 2.5

    # 3. Bounded --timeout exits cleanly with event="timeout"
    out_to = tmp_path / "timeout.json"
    alive_meta = runs_dir / "work-timeout-1"
    alive_meta.mkdir()
    (alive_meta / "meta.json").write_text(
        json.dumps(
            {"run_id": "work-timeout-1", "status": "running", "worker_pid": os.getpid()}
        ),
        encoding="utf-8",
    )
    rc_to = ops.main(
        [
            "watch-inbox",
            "--run-id",
            "work-timeout-1",
            "--runs-dir",
            str(runs_dir),
            "--messages-dir",
            str(msg_dir),
            "--until-event",
            "--interval",
            "0.05",
            "--timeout",
            "0.2",
            "--output",
            str(out_to),
        ]
    )
    assert rc_to == 0
    assert json.loads(out_to.read_text(encoding="utf-8"))["event"] == "timeout"


def test_telemetry_routing_and_preflight_gate_slots(
    tmp_path: Path, monkeypatch
) -> None:
    ops = _load_ops_module()
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    state_home = tmp_path / "vc-home"
    state_home.mkdir()
    monkeypatch.setenv("X9RUN_HOME", str(state_home))

    caps = tmp_path / "caps.json"
    caps.write_text(
        json.dumps(
            {
                "providers": {
                    "claude": {"available": True},
                    "codex": {"available": True},
                    "agy": {"available": True},
                    "omp": {"available": True},
                }
            }
        ),
        encoding="utf-8",
    )
    snap = tmp_path / "telemetry.json"
    snap.write_text(
        json.dumps(
            {
                "providers": {
                    "claude": {
                        "remaining_ratio": 0.90,
                        "stale": False,
                        "window_id": "anthropic:7d",
                    },
                    "codex": {
                        "remaining_ratio": 0.85,
                        "stale": False,
                        "window_id": "codex:7d",
                    },
                    "agy": {
                        "remaining_ratio": 0.80,
                        "stale": False,
                        "window_id": "agy:weekly",
                    },
                },
                "subproviders": {
                    "muse-code": {
                        "remaining_ratio": 0.0,
                        "stale": False,
                        "window_id": "muse:300m",
                    },
                    "cursor": {
                        "remaining_ratio": 0.92,
                        "stale": False,
                        "window_id": "cursor:weekly",
                    },
                },
                "models": {
                    "claude:fable": {
                        "remaining_ratio": 0.0,
                        "stale": False,
                        "window_id": "anthropic:7d:fable",
                    },
                },
                "audits": [
                    {
                        "schema": "x9eval.wave-audit.v1",
                        "runs": [
                            {
                                "run_id": "aud-1",
                                "agent": "agy",
                                "model": "gemini-4-neon-high",
                                "eligible_for_selection": False,
                                "embargo_verdict": "disqualified_embargo",
                                "embargo_hits": [
                                    {"severity": "major", "command": "pytest -q"}
                                ],
                            },
                            {
                                "run_id": "aud-2",
                                "agent": "agy",
                                "model": "gemini-4-neon-high",
                                "eligible_for_selection": False,
                                "embargo_verdict": "disqualified_embargo",
                                "embargo_hits": [
                                    {"severity": "major", "command": "cargo test"}
                                ],
                            },
                            {
                                "run_id": "aud-3",
                                "agent": "codex",
                                "model": "gpt-6.2-astra",
                                "eligible_for_selection": True,
                                "survived_w2": True,
                                "embargo_verdict": "clean",
                                "embargo_hits": [],
                            },
                        ],
                    }
                ],
                "evals": [
                    {
                        "candidates": [
                            {
                                "agent": "codex",
                                "model": "gpt-6.2-astra",
                                "mean_score": 4.9,
                                "verdict": "pass",
                            },
                        ]
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    cfg = tmp_path / "x9run.toml"
    cfg.write_text(
        '[agents.claude]\nmodels = ["claude-opus-5-5", "claude-sonnet-5-5"]\n'
        '[agents.omp]\nmodels = ["cursor/muse-wonder-1.0"]\n'
        '[agents.agy]\nmodels = ["gemini-4-carbon-high"]\n',
        encoding="utf-8",
    )

    out_route = tmp_path / "route.json"
    rc_route = ops.main(
        [
            "route",
            "claude:claude-fable-5-2:high,omp:muse-code/muse-wonder-1.0,agy:gemini-4-neon-high,codex:gpt-6.2-astra",
            "--config",
            str(cfg),
            "--repo",
            str(repo),
            "--state-home",
            str(state_home),
            "--capabilities-file",
            str(caps),
            "--telemetry-snapshot",
            str(snap),
            "--output",
            str(out_route),
            "--json",
        ]
    )
    assert rc_route == 1  # fable and muse-code are quota-blocked
    decision = json.loads(out_route.read_text(encoding="utf-8"))
    assert "claude:claude-fable-5-2:high" in decision["blocked_slots"]
    assert "omp:muse-code/muse-wonder-1.0" in decision["blocked_slots"]
    assert "agy:gemini-4-neon-high" in decision["demoted_slots"]

    by_slot = {s["slot"]: s for s in decision["slots"]}
    assert by_slot["claude:claude-fable-5-2:high"]["replacement"]["slot"].startswith(
        "claude:claude-"
    )
    assert (
        by_slot["omp:muse-code/muse-wonder-1.0"]["replacement"]["slot"]
        == "omp:cursor/muse-wonder-1.0"
    )
    assert decision["ranked_slots"][0]["slot"] == "codex:gpt-6.2-astra"

    # Preflight with explicit blocked selection refuses ready=True
    out_pre = tmp_path / "preflight_blocked.json"
    rc_pre = ops.main(
        [
            "preflight",
            "--repo",
            str(repo),
            "--selection",
            "claude:claude-fable-5-2",
            "--config",
            str(cfg),
            "--state-home",
            str(state_home),
            "--capabilities-file",
            str(caps),
            "--telemetry-snapshot",
            str(snap),
            "--output",
            str(out_pre),
        ]
    )
    assert rc_pre == 1
    pre_data = json.loads(out_pre.read_text(encoding="utf-8"))
    assert pre_data["ready"] is False
    assert any(
        "telemetry_slot_blocked:claude:claude-fable-5-2" in e
        for e in pre_data["errors"]
    )


def test_tokscale_snapshot_enriches_without_new_blocks(
    tmp_path: Path, monkeypatch
) -> None:
    ops = _load_ops_module()
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    state_home = tmp_path / "vc-home"
    state_home.mkdir()
    monkeypatch.setenv("X9RUN_HOME", str(state_home))
    monkeypatch.delenv("VIBECRAFTED_TOKSCALE_REFRESH", raising=False)
    monkeypatch.delenv("VIBECRAFTED_TOKSCALE_JSON", raising=False)

    caps = tmp_path / "caps.json"
    caps.write_text(
        json.dumps(
            {
                "providers": {
                    "claude": {"available": True},
                    "codex": {"available": True},
                    "agy": {"available": True},
                    "grok": {"available": True},
                    "omp": {"available": True},
                }
            }
        ),
        encoding="utf-8",
    )
    snap = tmp_path / "telemetry.json"
    snap.write_text(
        json.dumps(
            {
                "providers": {
                    "claude": {
                        "remaining_ratio": 0.90,
                        "stale": False,
                        "window_id": "anthropic:7d",
                    },
                    "codex": {
                        "remaining_ratio": 0.85,
                        "stale": False,
                        "window_id": "codex:7d",
                    },
                    "agy": {
                        "remaining_ratio": 0.80,
                        "stale": False,
                        "window_id": "agy:weekly",
                    },
                    "grok": {
                        "remaining_ratio": 0.95,
                        "stale": False,
                        "window_id": "grok:daily",
                    },
                },
                "models": {
                    "claude:fable": {
                        "remaining_ratio": 0.0,
                        "stale": False,
                        "window_id": "anthropic:7d:fable",
                    },
                },
                "tokscale": {
                    "groupBy": "client,model",
                    "entries": [
                        {
                            "client": "codex",
                            "model": "gpt-6.2-astra",
                            "provider": "openai",
                            "input": 1950,
                            "output": 500,
                            "cacheRead": 150,
                            "cacheWrite": 0,
                            "cost": 0.0,
                        },
                        {
                            "client": "grok",
                            "model": "grok-4.7",
                            "provider": "xai",
                            "input": 800,
                            "output": 220,
                            "cacheRead": 40,
                            "cacheWrite": 0,
                            "cost": 0.0,
                        },
                        {
                            "client": "claude",
                            "model": "claude-fable-5-2",
                            "provider": "anthropic",
                            "input": 999999,
                            "output": 999999,
                            "cacheRead": 1,
                            "cacheWrite": 0,
                            "cost": 0.0,
                        },
                    ],
                    "totalInput": 1002749,
                    "totalOutput": 1000719,
                    "totalCacheRead": 191,
                    "totalCacheWrite": 0,
                    "totalCost": 0.0,
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = tmp_path / "x9run.toml"
    cfg.write_text(
        '[agents.claude]\nmodels = ["claude-opus-5-5", "claude-fable-5-2"]\n'
        '[agents.codex]\nmodels = ["gpt-6.2-astra"]\n'
        '[agents.grok]\nmodels = ["grok-4.7"]\n',
        encoding="utf-8",
    )
    out_route = tmp_path / "route.json"
    rc_route = ops.main(
        [
            "route",
            "claude:claude-fable-5-2:high,codex:gpt-6.2-astra:high,grok:grok-4.7:high",
            "--config",
            str(cfg),
            "--repo",
            str(repo),
            "--state-home",
            str(state_home),
            "--capabilities-file",
            str(caps),
            "--telemetry-snapshot",
            str(snap),
            "--output",
            str(out_route),
            "--json",
        ]
    )
    assert rc_route == 1
    decision = json.loads(out_route.read_text(encoding="utf-8"))
    assert "claude:claude-fable-5-2:high" in decision["blocked_slots"]
    by_slot = {row["slot"]: row for row in decision["slots"]}
    astra = by_slot["codex:gpt-6.2-astra:high"]
    grok = by_slot["grok:grok-4.7:high"]
    fable = by_slot["claude:claude-fable-5-2:high"]
    assert astra["status"] != "blocked"
    assert grok["status"] != "blocked"
    assert astra["metrics"]["tokscale"]["input"] == 1950
    assert astra["metrics"]["tokscale"]["cache_read"] == 150
    assert astra["metrics"]["tokscale"]["pricing"] == "known"
    assert astra["metrics"]["tokscale"]["cost"] == 0.0
    assert grok["metrics"]["tokscale"]["output"] == 220
    assert grok["metrics"]["tokscale"]["pricing"] == "known"
    assert grok["metrics"]["tokscale"]["cost"] == 0.0
    assert fable["metrics"]["tokscale"]["input"] == 999999
    assert fable["status"] == "blocked"
    assert any("tokscale_usage:" in reason for reason in astra["reasons"])
    assert "snapshot:tokscale" in decision["evidence_sources"]
    assert decision["tokscale"]["models"]
    assert decision["tokscale"]["totals"]["pricing"] == "known"
    assert decision["tokscale"]["totals"]["cost"] == 0.0
    native = state_home / "telemetry" / "codex" / "quota.json"
    assert not native.exists()


def test_tokscale_fallback_retains_zero_and_rejects_invalid_costs(monkeypatch) -> None:
    ops = _load_ops_module()
    monkeypatch.setitem(
        sys.modules, "vibecrafted_core.runtime.telemetry.tokscale", None
    )

    raw = {
        "groupBy": "client,model",
        "entries": [
            {"client": "codex", "model": "known-zero", "cost": 0.0},
            {"client": "codex", "model": "missing-cost"},
            {"client": "codex", "model": "boolean-cost", "cost": False},
            {"client": "codex", "model": "negative-cost", "cost": -1.0},
        ],
        "totalCost": 0.0,
    }
    reading = ops._coerce_tokscale_reading(raw)
    assert reading is not None
    rows = {row["model"]: row for row in reading["models"]}
    assert rows["known-zero"]["pricing"] == "known"
    assert rows["known-zero"]["cost"] == 0.0
    for model in ("missing-cost", "boolean-cost", "negative-cost"):
        assert rows[model]["pricing"] == "unknown"
        assert rows[model]["cost"] is None
    assert reading["totals"]["pricing"] == "known"
    assert reading["totals"]["cost"] == 0.0

    normalized = {
        "schema": ops._TOKSCALE_SCHEMA,
        "models": [
            {
                "client": "codex",
                "model": "known-zero",
                "pricing": "known",
                "cost": 0.0,
            },
            {
                "client": "codex",
                "model": "explicit-unknown",
                "pricing": "unknown",
                "cost": 0.0,
            },
            {"client": "codex", "model": "missing-cost"},
        ],
        "totals": {"pricing": "known", "cost": 0.0},
    }
    normalized_reading = ops._coerce_tokscale_reading(normalized)
    assert normalized_reading is not None
    normalized_rows = {row["model"]: row for row in normalized_reading["models"]}
    assert normalized_rows["known-zero"]["pricing"] == "known"
    assert normalized_rows["known-zero"]["cost"] == 0.0
    for model in ("explicit-unknown", "missing-cost"):
        assert normalized_rows[model]["pricing"] == "unknown"
        assert normalized_rows[model]["cost"] is None
    assert normalized_reading["totals"]["pricing"] == "known"
    assert normalized_reading["totals"]["cost"] == 0.0


def test_tokscale_cache_consumed_without_refresh(tmp_path: Path, monkeypatch) -> None:
    ops = _load_ops_module()
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    state_home = tmp_path / "vc-home"
    cache_dir = state_home / "telemetry" / "tokscale"
    cache_dir.mkdir(parents=True)
    cache_dir.joinpath("models.json").write_text(
        json.dumps(
            {
                "groupBy": "client,model",
                "entries": [
                    {
                        "client": "codex",
                        "model": "gpt-6.2-astra",
                        "input": 42,
                        "output": 7,
                        "cacheRead": 3,
                        "cacheWrite": 0,
                        "cost": 0.0,
                    }
                ],
                "totalInput": 42,
                "totalOutput": 7,
                "totalCacheRead": 3,
                "totalCost": 0.0,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("X9RUN_HOME", str(state_home))
    monkeypatch.setenv("VIBECRAFTED_HOME", str(state_home))
    monkeypatch.delenv("VIBECRAFTED_TOKSCALE_REFRESH", raising=False)
    caps = tmp_path / "caps.json"
    caps.write_text(
        json.dumps({"providers": {"codex": {"available": True}}}),
        encoding="utf-8",
    )
    cfg = tmp_path / "x9run.toml"
    cfg.write_text('[agents.codex]\nmodels = ["gpt-6.2-astra"]\n', encoding="utf-8")
    out_route = tmp_path / "route-cache.json"
    rc = ops.main(
        [
            "route",
            "codex:gpt-6.2-astra",
            "--config",
            str(cfg),
            "--repo",
            str(repo),
            "--state-home",
            str(state_home),
            "--capabilities-file",
            str(caps),
            "--output",
            str(out_route),
            "--json",
        ]
    )
    assert rc == 0
    decision = json.loads(out_route.read_text(encoding="utf-8"))
    by_slot = {row["slot"]: row for row in decision["slots"]}
    assert by_slot["codex:gpt-6.2-astra"]["metrics"]["tokscale"]["input"] == 42
    assert by_slot["codex:gpt-6.2-astra"]["status"] != "blocked"


def test_route_blocks_invalid_agy_helium_variants_and_excludes_from_reroute(
    tmp_path: Path, monkeypatch
) -> None:
    ops = _load_ops_module()
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    state_home = tmp_path / "vc-home"
    state_home.mkdir()
    monkeypatch.setenv("X9RUN_HOME", str(state_home))
    monkeypatch.setenv("VIBECRAFTED_HOME", str(state_home))

    invalid_models = (
        "gemini-4-helium-xhigh.preview",
        "gemini-4-helium",
        "gemini-4-helium.preview",
        "GEMINI-4-HELIUM-HIGH",
        "gemini-4-helium_xhigh",
    )
    valid_models = (
        "gemini-helium-xhigh",
        "gemini-helium-high",
        "gemini-4-neon-high",
        "gemini-4-carbon-high",
    )
    for idx, model_id in enumerate(invalid_models):
        rdir = state_home / "runs" / f"work-261229-120000-0000{idx}"
        rdir.mkdir(parents=True)
        (rdir / "meta.json").write_text(
            json.dumps(
                {
                    "run_id": f"work-261229-120000-0000{idx}",
                    "agent": "agy",
                    "model_effective": model_id,
                    "status": "completed",
                }
            ),
            encoding="utf-8",
        )

    caps = tmp_path / "caps.json"
    caps.write_text(
        json.dumps({"providers": {"agy": {"available": True}}}),
        encoding="utf-8",
    )
    cfg = tmp_path / "poisoned.toml"
    cfg.write_text(
        "[agents.agy]\n"
        'models = ["gemini-4-neon-high", "gemini-4-helium-xhigh.preview", '
        '"gemini-4-helium", "gemini-4-helium.preview", '
        '"GEMINI-4-HELIUM-HIGH", "gemini-4-helium_xhigh"]\n',
        encoding="utf-8",
    )
    snap = tmp_path / "snap.json"
    snap.write_text(
        json.dumps(
            {
                "providers": {
                    "agy": {
                        "remaining_ratio": 0.95,
                        "stale": False,
                        "window_id": "agy:w",
                    },
                    "claude": {
                        "remaining_ratio": 0.0,
                        "stale": False,
                        "window_id": "c:w",
                    },
                    "codex": {
                        "remaining_ratio": 0.0,
                        "stale": False,
                        "window_id": "o:w",
                    },
                    "grok": {
                        "remaining_ratio": 0.0,
                        "stale": False,
                        "window_id": "g:w",
                    },
                    "cursor": {
                        "remaining_ratio": 0.0,
                        "stale": False,
                        "window_id": "u:w",
                    },
                    "omp": {"remaining_ratio": 0.0, "stale": False, "window_id": "m:w"},
                },
                "models": {
                    "agy:gemini-4-neon-high": {
                        "remaining_ratio": 0.0,
                        "stale": False,
                        "window_id": "n",
                    },
                    "agy:gemini-4-carbon-high": {
                        "remaining_ratio": 0.0,
                        "stale": False,
                        "window_id": "c",
                    },
                    "agy:gemini-helium-xhigh": {
                        "remaining_ratio": 0.0,
                        "stale": False,
                        "window_id": "hx",
                    },
                    "agy:gemini-helium-high": {
                        "remaining_ratio": 0.0,
                        "stale": False,
                        "window_id": "hh",
                    },
                    "agy:gemini-4-helium-xhigh.preview": {
                        "remaining_ratio": 1.0,
                        "stale": False,
                        "window_id": "bad",
                    },
                },
                "runs": [
                    {"agent": "agy", "model": m, "status": "completed"}
                    for m in invalid_models
                ],
            }
        ),
        encoding="utf-8",
    )

    # Every invalid variant must be blocked and never produce an invalid replacement.
    for invalid_model in invalid_models:
        dec = ops.evaluate_model_routing(
            selection=f"agy:{invalid_model}",
            config_path=str(cfg),
            repo=str(repo),
            state_home=str(state_home),
            telemetry_snapshot=str(snap),
            capabilities_file=str(caps),
        )
        assert dec["ready"] is False, invalid_model
        assert dec["slots"][0]["status"] == "blocked", invalid_model
        assert any(
            r.startswith("invalid_agy_model:") for r in dec["slots"][0]["reasons"]
        ), dec["slots"][0]["reasons"]
        assert dec["slots"][0]["replacement"] is None
        assert dec["recommended_slots"] == []

    # When a valid AGY slot is exhausted and only invalid helium variants have headroom, replacement is None.
    dec_exhausted = ops.evaluate_model_routing(
        selection="agy:gemini-4-neon-high",
        config_path=str(cfg),
        repo=str(repo),
        state_home=str(state_home),
        telemetry_snapshot=str(snap),
        capabilities_file=str(caps),
    )
    assert dec_exhausted["ready"] is False
    assert dec_exhausted["slots"][0]["replacement"] is None
    assert dec_exhausted["recommended_slots"] == []

    # Every valid AGY model remains eligible with healthy quota.
    healthy_snap = tmp_path / "healthy.json"
    healthy_snap.write_text(
        json.dumps(
            {
                "providers": {
                    "agy": {
                        "remaining_ratio": 0.90,
                        "stale": False,
                        "window_id": "agy:w",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    for valid_model in valid_models:
        dec_ok = ops.evaluate_model_routing(
            selection=f"agy:{valid_model}",
            config_path=str(cfg),
            repo=str(repo),
            state_home=str(state_home),
            telemetry_snapshot=str(healthy_snap),
            capabilities_file=str(caps),
        )
        assert dec_ok["ready"] is True, valid_model
        assert dec_ok["slots"][0]["status"] == "eligible", valid_model


def test_x9run_and_x9eval_skills_sync_charter_quota_and_red_tests_first() -> None:
    """Charter 2026-12-29 sync: live Quota-Before-Dispatch + Operator RED tests before COMPILE_EMBARGO workers."""
    x9run_skill = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    x9eval_skill = (SKILL_ROOT.parent / "x9eval" / "SKILL.md").read_text(
        encoding="utf-8"
    )

    for label, text in (
        ("x9run/SKILL.md", x9run_skill),
        ("x9eval/SKILL.md", x9eval_skill),
    ):
        assert "Quota-Before-Dispatch" in text, label
        assert "tokscale usage" in text, label
        assert "agy usage" in text, label
        assert "10%" in text and "25%" in text and "75%" in text, label
        assert "COMPILE_EMBARGO" in text, label
        low = text.lower()
        assert ("contract" in low or "regression" in low) and "before" in low, label
