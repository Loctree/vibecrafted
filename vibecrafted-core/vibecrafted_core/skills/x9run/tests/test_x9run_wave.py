"""Exercise the launcher CLI against isolated provider and runner fixtures."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

SKILL = Path(__file__).resolve().parents[1]


@pytest.fixture
def wave(tmp_path, monkeypatch):
    for name in (
        "X9RUN_CONFIG",
        "X9EVAL_CONFIG",
        "X9RUN_CAPABILITIES_FILE",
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
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("VIBECRAFTED_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("X9RUN_HOME", str(tmp_path / "state"))
    calls = tmp_path / "calls.jsonl"
    manifest = tmp_path / "wave.json"
    capabilities = tmp_path / "capabilities.json"
    capabilities.write_text(
        json.dumps(
            {
                "providers": {
                    name: {"available": True}
                    for name in ("claude", "codex", "agy", "grok", "cursor", "omp")
                },
            }
        )
    )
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

calls = Path(os.environ["X9EVAL_TEST_CALLS"])
path = Path(os.environ["X9EVAL_TEST_MANIFEST"])
prior = calls.read_text().splitlines() if calls.exists() else []
ordinal = len(prior) + 1
snapshot = json.loads(path.read_text()) if path.exists() else None
with calls.open("a") as handle:
    handle.write(json.dumps({"argv": sys.argv[1:], "snapshot": snapshot}) + "\\n")
if ordinal == int(os.environ.get("X9EVAL_TEST_FAIL_AT", "0")):
    print("runner rejected the launch", file=sys.stderr)
    sys.exit(7)
print("runner output before JSON")
print(json.dumps({
    "command": ["invoke", "--run-id", f"work-261127-100000-{ordinal:05d}"],
    "worktree_path": "/worktree",
    "report": "/report.md",
    "transcript": "/transcript.log",
}, indent=2))
if os.environ.get("X9EVAL_TEST_FAIL_AFTER_RECEIPT"):
    sys.exit(7)
"""
    )
    stub.chmod(0o755)
    for name, path in (
        ("X9_RUNNER", stub),
        ("X9EVAL_TEST_CALLS", calls),
        ("X9EVAL_TEST_MANIFEST", manifest),
        ("X9EVAL_CAPABILITIES_FILE", capabilities),
    ):
        monkeypatch.setenv(name, str(path))

    def run(*args: str):
        return subprocess.run(
            [
                sys.executable,
                str(SKILL / "scripts/x9run_wave.py"),
                *args,
                "--sleep",
                "0",
                "--retry-sleep",
                "0",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    return run, calls, manifest, capabilities


def tiny_config(path: Path, name: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'[defaults]\nfleets = "claude"\n[agents.claude]\nmodels = ["{name}"]\n'
    )
    return path


def read_calls(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_config_priority_without_merging(wave, tmp_path, monkeypatch):
    run, calls, _, _ = wave
    user_config = tiny_config(tmp_path / ".config/x9run/x9eval.toml", "user-model")
    env_config = tiny_config(tmp_path / "env.toml", "env-model")
    cli_config = tiny_config(tmp_path / "cli.toml", "cli-model")
    monkeypatch.setenv("X9EVAL_CONFIG", str(env_config))
    options = ("--prompt", "check", "--dry-run")
    for expected_path, model, flags in (
        (cli_config, "cli-model", ("--config", str(cli_config))),
        (env_config, "env-model", ()),
    ):
        result = run(*options, *flags)
        assert result.returncode == 0, result.stderr
        assert str(expected_path) in result.stdout
        assert model in result.stdout
        assert result.stdout.count("[dry-run]") == 1

    result = run("codex", *options)
    assert result.returncode == 2
    assert "known names: claude" in result.stderr

    monkeypatch.delenv("X9EVAL_CONFIG")
    result = run(*options)
    assert str(user_config) in result.stdout
    assert "user-model" in result.stdout
    user_config.unlink()
    result = run(*options)
    assert str(SKILL / "config.default.toml") in result.stdout
    assert result.stdout.count("[dry-run]") == 9
    assert not calls.exists()


def test_run_config_beside_the_plans_outranks_the_user_file(wave, tmp_path):
    """Two runs with different settings must not share one user-global file."""
    run, _, manifest, _ = wave
    user_config = tiny_config(tmp_path / ".config/x9run/x9eval.toml", "user-model")
    user_before = user_config.read_bytes()
    plans = tmp_path / "plans"
    plans.mkdir()
    (plans / "cut-01.md").touch()
    options = ("--plan-dir", str(plans), "--dry-run", "--manifest", str(manifest))

    result = run(*options)
    assert result.returncode == 0, result.stderr
    assert str(user_config) in result.stdout
    assert json.loads(manifest.read_text())["config"]["path"] == str(user_config)

    run_config = tiny_config(plans / "x9run.toml", "run-model")
    result = run(*options)
    assert result.returncode == 0, result.stderr
    assert "run-model" in result.stdout
    assert "user-model" not in result.stdout
    payload = json.loads(manifest.read_text())
    assert payload["config"] == {
        "path": str(run_config.resolve()),
        "sha256": hashlib.sha256(run_config.read_bytes()).hexdigest(),
    }
    assert payload["slots"] == [{"agent": "claude", "model": "run-model", "effort": ""}]
    assert user_config.read_bytes() == user_before

    cli_config = tiny_config(tmp_path / "cli.toml", "cli-model")
    result = run(*options, "--config", str(cli_config))
    assert "cli-model" in result.stdout


def test_fleet_name_can_mix_agents_and_nested_fleets(wave):
    run, calls, _, _ = wave
    result = run("x12", "-p", "check", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert "x12.slots[4]=xai -> xai.slots[1]=grok:grok-4.7:xhigh" in result.stdout
    assert result.stdout.count("[dry-run]") == 12
    assert not calls.exists()


@pytest.mark.parametrize(
    ("config", "selection", "error", "second_detail"),
    [
        (
            '[agents.claude]\nmodels=["one"]\n[fleets.claude]\nslots=["codex:two"]',
            "claude",
            "defined in both [fleets] and [agents]: claude",
            "",
        ),
        (
            '[fleets.a]\nslots=["b"]\n[fleets.b]\nslots=["a"]',
            "claude:one,a",
            "Fleet cycle: a -> b -> a",
            "",
        ),
        (
            '[agents.claude]\nmodels=["one:high"]\n[fleets.alpha]\nslots=["claude:one:high"]',
            "claude,alpha",
            "selection[1]=claude -> claude.models[1]=one:high",
            "selection[2]=alpha -> alpha.slots[1]=claude:one:high",
        ),
        (
            '[agents.claude]\nmodels=["one"]\n[fleets.a]\nslots=["typo"]',
            "claude,a",
            "Unknown fleet or agent 'typo'",
            "known names: a, claude",
        ),
    ],
)
def test_invalid_selection_fails_before_any_slot(
    wave, tmp_path, config, selection, error, second_detail
):
    run, calls, manifest, _ = wave
    config_path = tmp_path / "config.toml"
    config_path.write_text(config)
    result = run(
        selection,
        "-p",
        "check",
        "--config",
        str(config_path),
        "--manifest",
        str(manifest),
    )
    assert result.returncode == 2
    assert error in result.stderr
    assert second_detail in result.stderr
    assert not calls.exists()
    assert not manifest.exists()


def test_force_slots_can_override_only_the_count(wave, tmp_path):
    run, calls, _, _ = wave
    conf = tmp_path / "config.toml"
    conf.write_text('[defaults]\nmax_slots=1\n[agents.claude]\nmodels=["one", "two"]\n')
    opts = ("-p", "check", "--config", str(conf), "--dry-run")
    refused = run("claude", *opts)
    assert refused.returncode == 2
    assert "max_slots=1" in refused.stderr
    accepted = run("claude", *opts, "--force-slots")
    assert accepted.returncode == 0, accepted.stderr
    assert accepted.stdout.count("[dry-run]") == 2
    assert not calls.exists()


def test_agent_capabilities_reject_unknown_or_unavailable_before_launch(wave):
    run, calls, manifest, capabilities = wave
    opts = ("-p", "check", "--manifest", str(manifest))
    result = run("claude:one,missing:two", *opts)
    assert result.returncode == 2
    assert "Unknown agent 'missing'" in result.stderr
    assert "known agents: agy, claude" in result.stderr

    providers = json.loads(capabilities.read_text())
    providers["providers"]["cursor"] = {"available": False, "reason": "no binary"}
    capabilities.write_text(json.dumps(providers))
    result = run("claude:one,cursor:two", *opts)
    assert result.returncode == 2
    assert "Agent 'cursor' is unavailable: no binary" in result.stderr
    assert not calls.exists()
    assert not manifest.exists()


def test_pinned_slot_and_passthrough(wave, tmp_path):
    run, calls, _, _ = wave
    result = run(
        "grok:grok-4.7:xhigh",
        "-p",
        "quoted; literal",
        "--repo",
        "/some/target",
        "-b",
        "baseline",
        "--skill",
        "research",
        "--worktree",
        "false",
        "--runtime",
        "headless",
        "--custom=opaque",
    )
    assert result.returncode == 0, result.stderr
    assert read_calls(calls) == [
        {
            "argv": [
                "research",
                "grok",
                "--model",
                "grok-4.7",
                "--effort",
                "xhigh",
                "--repo",
                "/some/target",
                "--base",
                "baseline",
                "--worktree",
                "false",
                "--prompt",
                "quoted; literal",
                "--runtime",
                "headless",
                "--custom=opaque",
            ],
            "snapshot": None,
        }
    ]


@pytest.mark.parametrize("flag", ["--only=claude", "--model=override", "--eff=xhigh"])
def test_model_choice_has_one_owner(wave, flag):
    run, calls, _, _ = wave
    result = run("-p", "check", flag)
    assert result.returncode == 2
    assert "SELECTION" in result.stderr
    assert not calls.exists()


def test_default_slots_are_the_shipped_order_and_dry_run_has_no_calls(wave):
    run, calls, manifest, _ = wave
    result = run("--prompt", "check", "--dry-run", "--manifest", str(manifest))
    assert result.returncode == 0, result.stderr
    assert "AGENT\tMODEL\tEFFORT\tSOURCE ENTRY" in result.stdout
    assert "claude-opus-5-6 (unverified)" in result.stdout
    payload = json.loads(manifest.read_text())
    assert payload["dry_run"] is True
    assert payload["finalized"] is True
    assert [r["agent"] for r in payload["runs"]] == ["claude"] * 3 + ["codex"] * 3 + [
        "agy"
    ] * 3
    assert all(not row["run_id"] for row in payload["runs"])
    assert not calls.exists()


def test_plan_dir_pacing_pins_and_config_defaults(wave, tmp_path):
    run, calls, manifest, _ = wave
    conf = tmp_path / "config.toml"
    conf.write_text(
        '[defaults]\nfleets="codex"\nskill="implement"\nembargo=false\n'
        '[agents.codex]\nmodels=["one:high", "two"]\n'
    )
    plans = tmp_path / "plans"
    plans.mkdir()
    for name in ("w1-01.md", "cut-02.md", "cut-01.md", "ignored.md"):
        (plans / name).touch()
    result = run(
        "--plan-dir",
        str(plans),
        "-p",
        "addendum",
        "--config",
        str(conf),
        "--manifest",
        str(manifest),
        "--embargo",
    )
    assert result.returncode == 0, result.stderr
    entries = read_calls(calls)
    assert [entry["argv"][3] for entry in entries] == ["one", "two"] * 3
    assert all(entry["argv"][0] == "implement" for entry in entries)
    assert all(
        entry["argv"][-3:] == ["--prompt", "addendum", "--json"] for entry in entries
    )
    payload = json.loads(manifest.read_text())
    assert payload["embargo"] is True
    assert [Path(r["plan_file"]).name for r in payload["runs"]] == [
        "cut-01.md",
        "cut-01.md",
        "cut-02.md",
        "cut-02.md",
        "w1-01.md",
        "w1-01.md",
    ]


def test_manifest_is_published_per_slot_and_readable_after_failure(
    wave, tmp_path, monkeypatch
):
    run, calls, manifest, _ = wave
    monkeypatch.setenv("X9EVAL_TEST_FAIL_AT", "3")
    result = run(
        "claude:one,codex:two,agy:three,grok:four,cursor:five",
        "-p",
        "check",
        "--retries",
        "1",
        "--no-embargo",
        "--base",
        "test-base",
        "--manifest",
        str(manifest),
    )
    assert result.returncode == 7, result.stderr
    entries = read_calls(calls)
    assert [len(entry["snapshot"]["runs"]) for entry in entries] == [0, 1, 2]
    assert all(entry["snapshot"]["finalized"] is False for entry in entries)
    payload = json.loads(manifest.read_text())
    assert payload["schema"] == "x9eval.wave-manifest.v1"
    assert payload["finalized"] is False
    assert [row["launch_rc"] for row in payload["runs"]] == [0, 0, 7]
    assert payload["runs"][1]["run_id"] == "work-261127-100000-00002"
    assert payload["runs"][1]["worktree"] == "/worktree"
    assert payload["runs"][1]["transcript"] == "/transcript.log"

    audited = tmp_path / "audit.json"
    audit = subprocess.run(
        [
            sys.executable,
            str(SKILL / "scripts/x9run_ops.py"),
            "audit-wave",
            "--manifest",
            str(manifest),
            "--output",
            str(audited),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert audit.returncode == 1
    assert audited.exists(), audit.stderr
    receipt = json.loads(audited.read_text())
    assert receipt["total_runs"] == 2
    assert receipt["embargo_enabled"] is False
    assert receipt["runs"][1]["baseline_sha"] == "test-base"
    assert receipt["runs"][1]["report_path"] == "/report.md"


def test_runner_retries_before_advancing(wave, monkeypatch):
    run, calls, manifest, _ = wave
    monkeypatch.setenv("X9EVAL_TEST_FAIL_AT", "1")
    result = run(
        "claude:one", "-p", "check", "--retries", "2", "--manifest", str(manifest)
    )
    assert result.returncode == 0, result.stderr
    assert len(read_calls(calls)) == 2
    payload = json.loads(manifest.read_text())
    assert payload["finalized"] is True
    assert [row["run_id"] for row in payload["runs"]] == ["work-261127-100000-00002"]


def test_runner_failure_with_an_allocated_run_keeps_the_receipt(wave, monkeypatch):
    run, calls, manifest, _ = wave
    monkeypatch.setenv("X9EVAL_TEST_FAIL_AFTER_RECEIPT", "1")
    result = run(
        "claude:one", "-p", "check", "--retries", "3", "--manifest", str(manifest)
    )
    assert result.returncode == 7, result.stderr
    assert len(read_calls(calls)) == 1
    payload = json.loads(manifest.read_text())
    assert payload["finalized"] is False
    assert payload["runs"][0]["run_id"] == "work-261127-100000-00001"
    assert payload["runs"][0]["launch_rc"] == 7


def test_wave_blocks_quota_exhausted_slot_and_auto_reroute_substitutes_peer(
    wave, tmp_path, monkeypatch
):
    run, calls, manifest, _ = wave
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
                        "remaining_ratio": 0.90,
                        "stale": False,
                        "window_id": "anthropic:7d",
                    },
                    "codex": {
                        "remaining_ratio": 0.85,
                        "stale": False,
                        "window_id": "codex:7d",
                    },
                },
            }
        )
    )
    monkeypatch.setenv("X9RUN_TELEMETRY_FILE", str(snap))

    blocked = run(
        "claude:claude-fable-5-2:high", "-p", "check", "--manifest", str(manifest)
    )
    assert blocked.returncode == 2
    assert "Telemetry policy blocked slot(s)" in blocked.stderr
    assert not calls.exists()

    rerouted = run(
        "claude:claude-fable-5-2:high",
        "-p",
        "check",
        "--auto-reroute",
        "--manifest",
        str(manifest),
    )
    assert rerouted.returncode == 0, rerouted.stderr
    launched_calls = read_calls(calls)
    assert len(launched_calls) == 1
    assert "claude-fable-5-2" not in launched_calls[0]["argv"]
    payload = json.loads(manifest.read_text())
    assert payload["telemetry_policy"]["auto_reroute"] is True
    assert payload["slots"][0]["agent"] == "claude"
    assert payload["slots"][0]["model"] != "claude-fable-5-2"


def test_modern_default_fleet_catalog_and_x3_x9_resolution(wave, tmp_path):
    """x3/x9 resolve to the live-verified modern catalog with zero gemini-4-helium-* IDs."""
    import importlib.util
    import tomllib

    run, calls, manifest, _ = wave
    default_cfg = SKILL / "config.default.toml"
    parsed = tomllib.loads(default_cfg.read_text(encoding="utf-8"))

    # Verify shipped catalog matches both embedded fallback catalogs.
    ops_paths = (
        SKILL / "scripts/x9run_ops.py",
        SKILL.parent / "x9eval/scripts/x9eval_ops.py",
    )
    for ops_path in ops_paths:
        mod_name = f"_test_{ops_path.stem}_catalog"
        spec = importlib.util.spec_from_file_location(mod_name, ops_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.modules.pop(mod_name, None)
        fallback = mod._FALLBACK_CATALOG
        assert fallback["agents"] == parsed["agents"], ops_path
        assert fallback["fleets"] == parsed["fleets"], ops_path

    # No invalid gemini-4-helium-* ID anywhere in config.default.toml.
    raw_cfg = default_cfg.read_text(encoding="utf-8")
    assert "gemini-4-helium-" not in raw_cfg

    # Resolve x3.
    x3_manifest = tmp_path / "x3.json"
    res_x3 = run(
        "x3",
        "--config",
        str(default_cfg),
        "--prompt",
        "check",
        "--dry-run",
        "--manifest",
        str(x3_manifest),
    )
    assert res_x3.returncode == 0, res_x3.stderr
    x3_slots = json.loads(x3_manifest.read_text(encoding="utf-8"))["slots"]
    assert x3_slots == [
        {"agent": "claude", "model": "claude-sonnet-5-6", "effort": "xhigh"},
        {"agent": "codex", "model": "gpt-6.2-sol", "effort": "medium"},
        {"agent": "agy", "model": "gemini-helium-xhigh", "effort": ""},
    ]
    assert all(not s["model"].startswith("gemini-4-helium-") for s in x3_slots)

    # Resolve x9.
    res_x9 = run(
        "x9",
        "--config",
        str(default_cfg),
        "--prompt",
        "check",
        "--dry-run",
        "--manifest",
        str(manifest),
    )
    assert res_x9.returncode == 0, res_x9.stderr
    x9_slots = json.loads(manifest.read_text(encoding="utf-8"))["slots"]
    assert x9_slots == [
        {"agent": "claude", "model": "claude-opus-5-6", "effort": ""},
        {"agent": "claude", "model": "claude-sonnet-5-6", "effort": ""},
        {"agent": "claude", "model": "claude-haiku-5-5", "effort": ""},
        {"agent": "codex", "model": "gpt-6.2-sol", "effort": ""},
        {"agent": "codex", "model": "gpt-6.1-terra", "effort": ""},
        {"agent": "codex", "model": "gpt-6.3-astra", "effort": ""},
        {"agent": "agy", "model": "gemini-4-neon-high", "effort": ""},
        {"agent": "agy", "model": "gemini-4-carbon-high", "effort": ""},
        {"agent": "agy", "model": "gemini-helium-xhigh", "effort": ""},
    ]
    assert all(not s["model"].startswith("gemini-4-helium-") for s in x9_slots)
    assert not calls.exists()


def test_invalid_agy_gemini_4_helium_typo_fails_before_launch(wave):
    run, calls, manifest, _ = wave
    result = run(
        "agy:gemini-4-helium-xhigh",
        "-p",
        "check",
        "--dry-run",
        "--manifest",
        str(manifest),
    )
    assert result.returncode == 2
    assert "gemini-helium-xhigh" in result.stderr
    assert "without '-4-'" in result.stderr
    assert not calls.exists()
    assert not manifest.exists()


@pytest.mark.parametrize(
    ("invalid_model", "expected_hint"),
    [
        ("gemini-4-helium-xhigh.preview", "gemini-helium-xhigh.preview"),
        ("gemini-4-helium", "gemini-helium-<tier>"),
        ("gemini-4-helium.preview", "gemini-helium-preview"),
        ("GEMINI-4-HELIUM-HIGH", "gemini-helium-HIGH"),
        ("gemini-4-helium_xhigh", "gemini-helium-xhigh"),
    ],
)
def test_invalid_agy_gemini_4_helium_variants_fail_closed_everywhere(
    wave, tmp_path, invalid_model, expected_hint
):
    run, calls, manifest, _ = wave
    # Direct selection (even with --ignore-telemetry-blocks) must fail closed.
    direct = run(
        f"agy:{invalid_model}",
        "-p",
        "check",
        "--ignore-telemetry-blocks",
        "--dry-run",
        "--manifest",
        str(manifest),
    )
    assert direct.returncode == 2
    assert expected_hint in direct.stderr
    assert "without '-4-'" in direct.stderr

    # Config [agents.agy] and [fleets.bad] must also fail closed.
    cfg = tmp_path / "bad_agy.toml"
    cfg.write_text(
        f'[agents.agy]\nmodels = ["{invalid_model}"]\n'
        f'[fleets.bad]\nslots = ["agy:{invalid_model}"]\n',
        encoding="utf-8",
    )
    for sel in ("agy", "bad"):
        res = run(
            sel,
            "--config",
            str(cfg),
            "-p",
            "check",
            "--dry-run",
            "--manifest",
            str(manifest),
        )
        assert res.returncode == 2, (sel, invalid_model, res.stdout, res.stderr)
        assert "without '-4-'" in res.stderr

    assert not calls.exists()
    assert not manifest.exists()


@pytest.mark.parametrize(
    "valid_model",
    [
        "gemini-helium-xhigh",
        "gemini-helium-high",
        "gemini-4-neon-high",
        "gemini-4-carbon-high",
    ],
)
def test_valid_agy_models_remain_accepted(wave, valid_model):
    run, calls, manifest, _ = wave
    result = run(
        f"agy:{valid_model}",
        "-p",
        "check",
        "--dry-run",
        "--manifest",
        str(manifest),
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert payload["slots"] == [{"agent": "agy", "model": valid_model, "effort": ""}]
    assert not calls.exists()


def test_auto_reroute_never_substitutes_invalid_agy_helium_from_config_or_history(
    wave, tmp_path, monkeypatch
):
    run, calls, manifest, _ = wave
    state_home = tmp_path / "state"
    # Seed glowing completion history for invalid gemini-4-helium* variants.
    invalid_models = (
        "gemini-4-helium-xhigh.preview",
        "gemini-4-helium",
        "gemini-4-helium.preview",
        "GEMINI-4-HELIUM-HIGH",
        "gemini-4-helium_xhigh",
    )
    for idx, model_id in enumerate(invalid_models):
        rdir = state_home / "runs" / f"work-261229-120000-0000{idx}"
        rdir.mkdir(parents=True, exist_ok=True)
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

    # User config includes invalid gemini-4-helium* alongside valid neon-high.
    poisoned_cfg = tmp_path / "poisoned.toml"
    poisoned_cfg.write_text(
        "[agents.agy]\n"
        'models = ["gemini-4-neon-high", "gemini-4-helium-xhigh.preview", '
        '"gemini-4-helium", "GEMINI-4-HELIUM-HIGH", "gemini-4-helium_xhigh"]\n',
        encoding="utf-8",
    )

    # Case 1: neon-high exhausted, helium-xhigh eligible -> reroutes to valid helium-xhigh.
    snap_with_valid = tmp_path / "snap_valid.json"
    snap_with_valid.write_text(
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
                    "agy:gemini-helium-high": {
                        "remaining_ratio": 0.0,
                        "stale": False,
                        "window_id": "hh",
                    },
                    "agy:gemini-helium-xhigh": {
                        "remaining_ratio": 0.60,
                        "stale": False,
                        "window_id": "hx",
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
    monkeypatch.setenv("X9RUN_TELEMETRY_FILE", str(snap_with_valid))
    rerouted = run(
        "agy:gemini-4-neon-high",
        "--config",
        str(poisoned_cfg),
        "-p",
        "check",
        "--auto-reroute",
        "--manifest",
        str(manifest),
    )
    assert rerouted.returncode == 0, rerouted.stderr
    launched = read_calls(calls)
    assert len(launched) == 1
    assert launched[0]["argv"][:4] == [
        "workflow",
        "agy",
        "--model",
        "gemini-helium-xhigh",
    ]
    assert "gemini-4-helium" not in json.dumps(launched).lower()

    # Case 2: EVERY valid AGY/peer model exhausted, ONLY invalid gemini-4-helium* has headroom -> fails closed!
    calls.unlink()
    manifest_fail = tmp_path / "wave_fail.json"
    snap_all_valid_exhausted = tmp_path / "snap_all_exhausted.json"
    snap_all_valid_exhausted.write_text(
        json.dumps(
            {
                "providers": {
                    "agy": {
                        "remaining_ratio": 0.99,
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
                    "agy:gemini-helium-high": {
                        "remaining_ratio": 0.0,
                        "stale": False,
                        "window_id": "hh",
                    },
                    "agy:gemini-helium-xhigh": {
                        "remaining_ratio": 0.0,
                        "stale": False,
                        "window_id": "hx",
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
    monkeypatch.setenv("X9RUN_TELEMETRY_FILE", str(snap_all_valid_exhausted))
    blocked = run(
        "agy:gemini-4-neon-high",
        "--config",
        str(poisoned_cfg),
        "-p",
        "check",
        "--auto-reroute",
        "--manifest",
        str(manifest_fail),
    )
    assert blocked.returncode == 2
    assert "Telemetry policy blocked slot(s)" in blocked.stderr
    assert not calls.exists()
    assert not manifest_fail.exists()
