"""Optional tokscale adapter: cache, refresh, raw JSON import, no fabricated billing."""

from __future__ import annotations

import json
import shutil
import stat
from pathlib import Path

import pytest
from vibecrafted_core import routing
from vibecrafted_core.runtime.telemetry import tokscale

MODELS_JSON = {
    "groupBy": "client,model",
    "entries": [
        {
            "client": "claude",
            "model": "claude-opus-5-5",
            "provider": "anthropic",
            "input": 1600,
            "output": 440,
            "cacheRead": 90,
            "cacheWrite": 20,
            "reasoning": 0,
            "messageCount": 2,
            "cost": 0.0,
        },
        {
            "client": "codex",
            "model": "gpt-6.2-astra",
            "provider": "openai",
            "input": 1950,
            "output": 500,
            "cacheRead": 150,
            "cacheWrite": 0,
            "reasoning": 0,
            "messageCount": 1,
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
            "reasoning": 0,
            "messageCount": 1,
            "cost": 0.0,
        },
        {
            "client": "mystery-cli",
            "model": "mystery-9",
            "provider": "unknown",
            "input": 12,
            "output": 3,
            "cacheRead": 0,
            "cacheWrite": 0,
            "messageCount": 1,
            "cost": 0.0,
        },
    ],
    "totalInput": 4362,
    "totalOutput": 1163,
    "totalCacheRead": 280,
    "totalCacheWrite": 20,
    "totalMessages": 5,
    "totalCost": 0.0,
}


def _env(home: Path, **extra: str) -> dict[str, str]:
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "VIBECRAFTED_HOME": str(home / "vc-home"),
        "VIBECRAFTED_TOKSCALE_HOME": str(home),
        "VIBECRAFTED_TOKSCALE_BIN": "tokscale",
        "VIBECRAFTED_TOKSCALE_REFRESH": "1",
    }
    env.update(extra)
    Path(env["VIBECRAFTED_HOME"]).mkdir(parents=True, exist_ok=True)
    return env


def test_disabled_does_not_spawn(tmp_path: Path) -> None:
    def boom(*_args, **_kwargs):
        raise AssertionError("tokscale must not spawn when disabled")

    reading = tokscale.collect_tokscale_usage(
        env=_env(tmp_path, VIBECRAFTED_TOKSCALE_DISABLE="1"),
        runner=boom,
    )
    assert reading["status"] == "unavailable"
    assert reading["reason"] == "disabled"


def test_startup_without_refresh_does_not_spawn(tmp_path: Path) -> None:
    def boom(*_args, **_kwargs):
        raise AssertionError("startup must consume cache, not spawn tokscale")

    env = _env(tmp_path)
    env.pop("VIBECRAFTED_TOKSCALE_REFRESH")
    env.pop("VIBECRAFTED_TOKSCALE_HOME")
    reading = tokscale.collect_tokscale_usage(env=env, runner=boom)
    assert reading["status"] == "unavailable"
    assert reading["reason"] == "cache_absent"


def test_refresh_allows_operator_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path.resolve()))
    calls: list[list[str]] = []

    def runner(cmd, *, timeout, env):
        calls.append(list(cmd))
        return 0, json.dumps(MODELS_JSON), "unpriced", False

    env = _env(tmp_path)
    env.pop("VIBECRAFTED_TOKSCALE_HOME")
    reading = tokscale.collect_tokscale_usage(env=env, runner=runner)
    assert calls, "explicit refresh must run against operator home"
    assert str(tmp_path) in calls[0]
    assert reading["status"] == "partial"
    assert tokscale.match_slot(reading, "codex", "gpt-6.2-astra")["input"] == 1950
    cache = tokscale.cache_path(env)
    assert cache.is_file()


def test_absent_cli(tmp_path: Path) -> None:
    env = _env(tmp_path)
    env.pop("VIBECRAFTED_TOKSCALE_BIN")
    env["PATH"] = str(tmp_path / "empty-bin")
    (tmp_path / "empty-bin").mkdir()
    reading = tokscale.collect_tokscale_usage(env=env)
    assert reading["status"] == "absent"
    assert reading["reason"] == "cli_absent"


def test_parses_models_json_with_unknown_pricing(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def runner(cmd, *, timeout, env):
        calls.append(list(cmd))
        assert "--json" in cmd
        assert cmd[cmd.index("--json") - 1] == "models"
        assert "--full" not in cmd
        assert "--workspace" not in cmd
        assert "login" not in cmd
        assert "submit" not in cmd
        assert str(tmp_path) in cmd
        return (
            0,
            json.dumps(MODELS_JSON),
            "tokscale: some usage is partial, unpriced, or has stale pricing",
            False,
        )

    reading = tokscale.collect_tokscale_usage(env=_env(tmp_path), runner=runner)
    assert reading["schema"] == tokscale.SCHEMA
    assert reading["status"] == "partial"
    assert reading["provenance"]["home"] == "<source-home>"
    assert str(tmp_path) not in json.dumps(reading)
    astra = tokscale.match_slot(reading, "codex", "gpt-6.2-astra")
    grok = tokscale.match_slot(reading, "grok", "grok-4.7")
    opus = tokscale.match_slot(reading, "claude", "claude-opus-5-5")
    assert astra is not None
    assert astra["input"] == 1950
    assert astra["cache_read"] == 150
    assert astra["output"] == 500
    assert astra["pricing"] == "unknown"
    assert astra["cost"] is None
    assert grok is not None and grok["pricing"] == "unknown" and grok["cost"] is None
    assert opus is not None and opus["cache_write"] == 20
    mystery = next(m for m in reading["models"] if m["client"] == "mystery-cli")
    assert mystery["agent"] is None
    assert mystery["familiar_client"] is False
    assert reading["totals"]["pricing"] == "unknown"
    assert reading["totals"]["cost"] is None
    assert getattr(tokscale, "MAX_MODELS", None) is None
    assert getattr(tokscale, "MAX_USAGE_ROWS", None) is None
    assert getattr(tokscale, "MAX_STDOUT_BYTES", None) is None

    env = _env(tmp_path)
    env.pop("VIBECRAFTED_TOKSCALE_REFRESH")

    def boom(*_args, **_kwargs):
        raise AssertionError("cached startup must not spawn")

    cached = tokscale.collect_tokscale_usage(env=env, runner=boom)
    assert tokscale.match_slot(cached, "codex", "gpt-6.2-astra")["input"] == 1950


def test_explicit_timeout_and_malformed_json(tmp_path: Path) -> None:
    def timeout_runner(cmd, *, timeout, env):
        assert timeout == 0.2
        return 124, "", "timeout", True

    timed = tokscale.collect_tokscale_usage(
        env=_env(tmp_path, VIBECRAFTED_TOKSCALE_TIMEOUT_S="0.2"),
        runner=timeout_runner,
    )
    assert timed["status"] == "timeout"

    def bad_json(cmd, *, timeout, env):
        return 0, "not-json", "", False

    malformed = tokscale.collect_tokscale_usage(env=_env(tmp_path), runner=bad_json)
    assert malformed["status"] == "error"
    assert malformed["reason"] == "models_malformed_json"
    assert "not-json" in " ".join(malformed["diagnostics"])


def test_default_collection_has_no_hidden_timeout(tmp_path: Path) -> None:
    def runner(cmd, *, timeout, env):
        assert timeout is None
        return 0, json.dumps(MODELS_JSON), "", False

    reading = tokscale.collect_tokscale_usage(env=_env(tmp_path), runner=runner)
    assert reading["status"] == "observed"


def test_usage_opt_in_allows_operator_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path.resolve()))
    calls: list[list[str]] = []

    def runner(cmd, *, timeout, env):
        calls.append(list(cmd))
        return 0, json.dumps(MODELS_JSON), "unpriced", False

    env = _env(tmp_path, VIBECRAFTED_TOKSCALE_USAGE="1")
    env.pop("VIBECRAFTED_TOKSCALE_HOME")
    reading = tokscale.collect_tokscale_usage(env=env, runner=runner)
    assert any("usage" in cmd for cmd in calls)
    assert reading["provenance"]["usage_opt_in"] is True


def test_usage_opt_in_parses_empty_list(tmp_path: Path) -> None:
    def runner(cmd, *, timeout, env):
        if "models" in cmd:
            return 0, json.dumps(MODELS_JSON), "unpriced", False
        assert "usage" in cmd
        assert "--offline" not in cmd
        assert "--home" not in cmd
        return 0, "[]", "", False

    isolated = tmp_path / "iso"
    isolated.mkdir()
    reading = tokscale.collect_tokscale_usage(
        env=_env(isolated, VIBECRAFTED_TOKSCALE_USAGE="1"),
        runner=runner,
    )
    assert reading["usage"] == []
    assert reading["provenance"]["usage_opt_in"] is True


def test_known_positive_cost_kept() -> None:
    models, totals, _ = tokscale.parse_models_payload(
        {
            "entries": [
                {
                    "client": "claude",
                    "model": "claude-opus-5-5",
                    "input": 10,
                    "output": 2,
                    "cacheRead": 0,
                    "cacheWrite": 0,
                    "cost": 1.25,
                }
            ],
            "totalCost": 1.25,
            "totalInput": 10,
            "totalOutput": 2,
            "totalCacheRead": 0,
            "totalCacheWrite": 0,
            "totalMessages": 1,
        },
        unpriced=False,
    )
    assert models[0]["pricing"] == "known"
    assert models[0]["cost"] == 1.25
    assert totals["pricing"] == "known"


def test_reported_zero_cost_is_known_not_missing_price() -> None:
    models, totals, diagnostics = tokscale.parse_models_payload(MODELS_JSON)
    assert diagnostics == ["unfamiliar_client:mystery-cli"]
    assert all(row["pricing"] == "known" and row["cost"] == 0.0 for row in models)
    assert totals["pricing"] == "known"
    assert totals["cost"] == 0.0


def test_malformed_optional_fields_are_nonfatal_and_visible() -> None:
    models, _totals, diagnostics = tokscale.parse_models_payload(
        {
            "entries": [
                {
                    "client": "codex",
                    "model": "gpt-6.2-astra",
                    "input": "oops",
                    "output": 4,
                    "cacheRead": None,
                    "cost": "n/a",
                },
                "not-an-object",
            ],
            "totalInput": 4,
            "totalOutput": 4,
        },
        unpriced=False,
    )
    assert len(models) == 1
    assert models[0]["input"] == 0
    assert models[0]["output"] == 4
    assert models[0]["pricing"] == "unknown"
    assert any("malformed_optional:input:gpt-6.2-astra" in item for item in diagnostics)
    assert any("malformed_optional:cost:gpt-6.2-astra" in item for item in diagnostics)
    assert any("models_entry_skipped:1" in item for item in diagnostics)


def test_does_not_truncate_model_rows() -> None:
    entries = [
        {
            "client": "codex",
            "model": f"gpt-6.2-astra-{index}",
            "input": index,
            "output": 1,
            "cacheRead": 0,
            "cacheWrite": 0,
            "cost": 0.0,
        }
        for index in range(80)
    ]
    models, _totals, diagnostics = tokscale.parse_models_payload(
        {"entries": entries, "totalInput": sum(range(80))},
        unpriced=True,
    )
    assert len(models) == 80
    assert not any("truncated" in item for item in diagnostics)


def test_import_raw_tokscale_json(tmp_path: Path) -> None:
    raw_path = tmp_path / "models.json"
    raw_path.write_text(json.dumps(MODELS_JSON), encoding="utf-8")
    vc_home = tmp_path / "vc-home"
    vc_home.mkdir()

    def boom(*_args, **_kwargs):
        raise AssertionError("import path must not spawn tokscale")

    reading = tokscale.collect_tokscale_usage(
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
            "VIBECRAFTED_HOME": str(vc_home),
            "VIBECRAFTED_TOKSCALE_JSON": str(raw_path),
        },
        runner=boom,
    )
    assert reading["source"] == "import:tokscale-json"
    assert tokscale.match_slot(reading, "grok", "grok-4.7")["output"] == 220
    cached = tokscale.cache_path({"VIBECRAFTED_HOME": str(vc_home)})
    assert cached.is_file()


def test_coerce_raw_models_json() -> None:
    reading = tokscale.coerce_payload(MODELS_JSON, source="snapshot:tokscale")
    assert reading is not None
    assert reading["schema"] == tokscale.SCHEMA
    assert tokscale.match_slot(reading, "codex", "gpt-6.2-astra")["cache_read"] == 150


def test_snapshot_age_is_exposed_without_a_hard_stale_cut(tmp_path: Path) -> None:
    raw = {
        "schema": tokscale.SCHEMA,
        "status": "observed",
        "generated_at": "2020-01-01T00:00:00Z",
        "models": [
            {
                "agent": "codex",
                "client": "codex",
                "model": "gpt-6.2-astra",
                "input": 1,
                "output": 1,
                "cache_read": 0,
                "cache_write": 0,
                "pricing": "unknown",
            }
        ],
        "totals": {},
    }
    reading = tokscale.reading_from_dict(raw, now=1_700_000_000)
    assert reading is not None
    assert reading["status"] == "observed"
    assert reading["freshness"]["age_seconds"] > 24 * 3600
    assert reading["freshness"]["stale"] is False


def test_maybe_collect_skips_without_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("VIBECRAFTED_TOKSCALE_HOME", raising=False)
    monkeypatch.delenv("VIBECRAFTED_TOKSCALE_USAGE", raising=False)
    monkeypatch.delenv("VIBECRAFTED_TOKSCALE_DISABLE", raising=False)
    monkeypatch.delenv("VIBECRAFTED_TOKSCALE_REFRESH", raising=False)
    monkeypatch.delenv("VIBECRAFTED_TOKSCALE_JSON", raising=False)
    monkeypatch.setenv("VIBECRAFTED_HOME", str(tmp_path / "empty-vc"))
    assert routing.maybe_collect_tokscale(state_home=tmp_path / "empty-vc") is None


def test_model_routing_uses_snapshot_tokscale_without_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vc_home = tmp_path / "vc-home"
    vc_home.mkdir()
    caps = tmp_path / "caps.json"
    caps.write_text(
        json.dumps(
            {
                "providers": {
                    "claude": {"available": True},
                    "codex": {"available": True},
                    "agy": {"available": True},
                    "grok": {"available": True},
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
                        "remaining_ratio": 0.0,
                        "stale": False,
                        "window_id": "anthropic:5h",
                    },
                    "codex": {
                        "remaining_ratio": 0.88,
                        "stale": False,
                        "window_id": "codex:7d",
                    },
                    "agy": {
                        "remaining_ratio": 0.75,
                        "stale": False,
                        "window_id": "agy:weekly",
                    },
                    "grok": {
                        "remaining_ratio": 0.95,
                        "stale": False,
                        "window_id": "grok:daily",
                    },
                },
                "tokscale": {
                    **MODELS_JSON,
                    "entries": [
                        {**entry, "model": "gpt-6.3-astra"}
                        if entry["model"] == "gpt-6.2-astra"
                        else entry
                        for entry in MODELS_JSON["entries"]
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("VIBECRAFTED_HOME", str(vc_home))
    monkeypatch.setenv("X9RUN_HOME", str(vc_home))
    monkeypatch.delenv("VIBECRAFTED_TOKSCALE_REFRESH", raising=False)
    decision = routing.evaluate_model_routing(
        tier="profesor",
        telemetry_snapshot=snap,
        state_home=vc_home,
        capabilities_file=caps,
    )
    by_slot = {row["slot"]: row for row in decision["slots"]}
    astra = by_slot["codex:gpt-6.3-astra:high"]
    grok = by_slot["grok:grok-4.7:high"]
    assert astra["status"] != "blocked"
    assert grok["status"] != "blocked"
    assert astra["metrics"]["tokscale"]["input"] == 1950
    assert astra["metrics"]["tokscale"]["pricing"] == "known"
    assert astra["metrics"]["tokscale"]["cost"] == 0.0
    assert grok["metrics"]["tokscale"]["output"] == 220
    assert any(s.startswith("claude:") for s in decision["blocked_slots"])
    assert "snapshot:tokscale" in decision["evidence_sources"]
    assert decision["tokscale"]["models"]
    native_quota = vc_home / "telemetry" / "codex" / "quota.json"
    assert not native_quota.exists()


def test_failed_refresh_keeps_existing_cache(tmp_path: Path) -> None:
    env = _env(tmp_path)

    def ok_runner(cmd, *, timeout, env):
        return 0, json.dumps(MODELS_JSON), "unpriced", False

    first = tokscale.collect_tokscale_usage(env=env, runner=ok_runner)
    assert tokscale.match_slot(first, "codex", "gpt-6.2-astra")

    def fail_runner(cmd, *, timeout, env):
        return 1, "", "boom", False

    kept = tokscale.collect_tokscale_usage(env=env, runner=fail_runner)
    assert tokscale.match_slot(kept, "codex", "gpt-6.2-astra")["input"] == 1950
    assert any("refresh_failed_kept_cache" in item for item in kept["diagnostics"])


def _plant_sessions(home: Path) -> None:
    claude = home / ".claude/projects/-tmp-vc-tokscale"
    claude.mkdir(parents=True)
    (claude / "session-opus.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-12-15T12:00:00.000Z",
                "message": {
                    "model": "claude-opus-5-5",
                    "usage": {
                        "input_tokens": 1200,
                        "output_tokens": 340,
                        "cache_read_input_tokens": 80,
                        "cache_creation_input_tokens": 20,
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    codex = home / ".codex/sessions/2026/12/15"
    codex.mkdir(parents=True)
    (codex / "rollout-astra.jsonl").write_text(
        json.dumps(
            {
                "timestamp": "2026-12-15T12:00:00.000Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "model": "gpt-6.2-astra",
                        "last_token_usage": {
                            "input_tokens": 2100,
                            "cached_input_tokens": 150,
                            "output_tokens": 500,
                        },
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )


@pytest.mark.skipif(shutil.which("tokscale") is None, reason="tokscale CLI absent")
def test_real_tokscale_offline_models_isolated_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "iso-home"
    home.mkdir()
    _plant_sessions(home)
    vc_home = tmp_path / "vc-home"
    vc_home.mkdir()
    sentinel_dir = tmp_path / "untouched-config"
    sentinel_dir.mkdir()
    sentinel = sentinel_dir / "settings.json"
    sentinel.write_text('{"keep": true}\n', encoding="utf-8")
    before = sentinel.read_text(encoding="utf-8")
    monkeypatch.setenv("VIBECRAFTED_TOKSCALE_HOME", str(home))
    monkeypatch.setenv("VIBECRAFTED_TOKSCALE_REFRESH", "1")
    monkeypatch.setenv("VIBECRAFTED_HOME", str(vc_home))
    monkeypatch.setenv(
        "VIBECRAFTED_TOKSCALE_BIN", shutil.which("tokscale") or "tokscale"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    reading = tokscale.collect_tokscale_usage()
    assert reading["status"] in {"observed", "partial"}
    assert tokscale.match_slot(reading, "codex", "gpt-6.2-astra") is not None
    assert tokscale.match_slot(reading, "claude", "claude-opus-5-5") is not None
    assert reading["provenance"]["commands"]
    assert "--full" not in json.dumps(reading["provenance"]["commands"])
    assert sentinel.read_text(encoding="utf-8") == before
    forbidden = {"login", "submit", "config", "--workspace"}
    for cmd in reading["provenance"]["commands"]:
        assert not forbidden.intersection(cmd)
    cache = vc_home / "telemetry" / "tokscale" / "models.json"
    assert cache.is_file()
    monkeypatch.delenv("VIBECRAFTED_TOKSCALE_REFRESH")
    cached = tokscale.collect_tokscale_usage()
    assert tokscale.match_slot(cached, "codex", "gpt-6.2-astra") is not None


@pytest.mark.skipif(shutil.which("tokscale") is None, reason="tokscale CLI absent")
def test_real_cli_cancellation_via_timeout(tmp_path: Path) -> None:
    home = tmp_path / "iso-home"
    home.mkdir()
    blocker = tmp_path / "hang-tokscale"
    blocker.write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
    blocker.chmod(blocker.stat().st_mode | stat.S_IEXEC)
    reading = tokscale.collect_tokscale_usage(
        env=_env(
            home,
            VIBECRAFTED_TOKSCALE_BIN=str(blocker),
            VIBECRAFTED_TOKSCALE_TIMEOUT_S="0.2",
        )
    )
    assert reading["status"] == "timeout"
